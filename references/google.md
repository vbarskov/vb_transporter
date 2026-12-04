# Google Play

## Подключение

Включите Google Play Android Developer API в проекте Google Cloud. Создайте сервисный аккаунт и добавьте его адрес через **Users and permissions** в Play Console. Предоставьте доступ к нужному приложению и разрешения на действия, которые предстоит выполнить. Для отправки production-релиза нужны права на релизы. Для карточки и товаров требуются соответствующие права на управление приложением и монетизацией. Храните JSON-ключ вне проекта. В профиле укажите путь в `serviceAccountPath`. Для онлайн-команд установите `python3 -m pip install 'google-auth[requests]'` в используемом виртуальном окружении. [Подключение API](https://developers.google.com/android-publisher/getting_started)

`connect` запрашивает список релизов выбранного трека. Успех подтверждает доступ на чтение к приложению. Новое приложение и первую загрузку подписанного артефакта оформляют в Play Console. Там же принимают соглашения, настраивают подпись и выполняют требования, которые Play показывает для аккаунта. [Предварительные условия Edits API](https://developers.google.com/android-publisher/edits)

Офлайн-план для конкретного приложения можно получить из каталога плагина. В аргументе `--manifest` укажите путь к манифесту своего продукта.

```sh
bin/vb-transporter plan --store google --manifest /path/to/product/distribution.json
```

Для онлайн-команд доступны переменная среды `GOOGLE_APPLICATION_CREDENTIALS` с абсолютным путём к JSON-ключу или аргумент `--profile /path/to/private-profile.json`. Во втором случае профиль содержит объект `google` с полем `serviceAccountPath`.

## Карточка и изображения

В `platforms.google` задайте `packageName`, `defaultLocale`, `versionCode`, `artifact` и локали. `track` по умолчанию равен `production`. `contactEmail`, `contactWebsite` и `contactPhone` публикуют пользовательские контакты. В каждой записи `locales` доступны `title`, `shortDescription`, `fullDescription` и `video` (URL проморолика YouTube). Для release notes укажите `releaseNotes` внутри локали или словарь `releaseNotes` на уровне Google. Для имени релиза доступно `releaseName`. [Поля карточки](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.listings) · [Контакты приложения](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.details)

Каждый ключ `locales.<язык>.images` содержит упорядоченный массив путей относительно манифеста. `icon`, `featureGraphic` и `tvBanner` принимают по одному файлу. Для скриншотов доступны `phoneScreenshots`, `sevenInchScreenshots`, `tenInchScreenshots`, `tvScreenshots` и `wearScreenshots`. Адаптер сверяет SHA-256 и порядок. Изменённую галерею он целиком заменяет в текущей транзакции. Для сохранения существующей галереи пропустите её ключ. [Типы изображений](https://developers.google.com/android-publisher/api-ref/rest/v3/AppImageType) · [Изображения](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.images)

## Покупки и подписки

`purchases` содержит записи с уникальным `productId`, типом `oneTimeProduct` или `subscription` и строкой `regionsVersion`. Для цен используйте версию регионов, по которой подготовлена матрица цен. Google возвращает её в `regionVersion.version` при пересчёте цен. Выбор регионов, сумм, периодов и налоговой категории принадлежит владельцу продукта. [Версия регионов](https://developers.google.com/android-publisher/api-ref/rest/v3/RegionsVersion) · [Пересчёт цен](https://developers.google.com/android-publisher/api-ref/rest/v3/monetization/convertRegionPrices)

Ниже показана структура подписки с примером цены для одного региона.

```json
{
  "type": "subscription",
  "productId": "monthly_access",
  "regionsVersion": "2022/02",
  "listings": [
    {"languageCode": "en-US", "title": "Monthly access", "description": "Access for one month"}
  ],
  "basePlans": [{
    "basePlanId": "monthly",
    "autoRenewingBasePlanType": {"billingPeriodDuration": "P1M"},
    "regionalConfigs": [{
      "regionCode": "US",
      "newSubscriberAvailability": true,
      "price": {"currencyCode": "USD", "units": "3", "nanos": 990000000}
    }]
  }]
}
```

Для разового товара замените `basePlans` на `purchaseOptions` и укажите `type: "oneTimeProduct"`. Например, одна покупка содержит `purchaseOptionId`, `buyOption: {}` и `regionalPricingAndAvailabilityConfigs` с полями `regionCode`, `price`, `availability`. При частичном обновлении адаптер сравнивает объявленные поля, объединяет локали, тарифы, опции и регионы по их идентификаторам и отправляет маску изменённых полей. Для предложения, скидки, миграции действующих подписчиков на новые цены или активации опции используйте соответствующую страницу Play Console. [Разовые покупки](https://developers.google.com/android-publisher/api-ref/rest/v3/monetization.onetimeproducts) · [Подписки и базовые планы](https://developers.google.com/android-publisher/api-ref/rest/v3/monetization.subscriptions)

**Изменения товаров и цен применяются к каталогу при выполнении `apply`.** Google обрабатывает монетизацию отдельно от транзакции релиза. Изменение цены действующего плана может повлиять на новые продажи до отправки версии на проверку. При обрыве связи повторный `apply` сначала читает каталог и отправляет оставшиеся изменения. [Исключения managed publishing](https://support.google.com/googleplay/android-developer/answer/9859654)

## Проверка AAB и деклараций

`plan` читает манифест из указанного AAB и сверяет package name и версию. Для проверки подписи нужен JDK с `jarsigner`. Отчёт показывает SDK, разрешения и поддержку страниц 16 КБ, включая выравнивание нативных библиотек. `upload` проверяет файл перед загрузкой. [Страницы памяти 16 КБ](https://developer.android.com/guide/practices/page-sizes)

`reviewChecks` показывает, какие декларации проверить в **App content** по разрешениям AAB. Для видео, показывающего работу фонового воспроизведения, добавьте HTTPS-ссылку в `platforms.google.review.foregroundServiceVideos.mediaPlayback`. Это отдельный материал для ревью. Статус заполнения декларации проверяется в Play Console. [Декларация foreground services](https://support.google.com/googleplay/android-developer/answer/13392821)

## Выпуск в Production

Чтобы сохранить черновик с подписанным AAB, используйте `release-draft --store google --track production`. Команда обновляет только выбранный черновик и проверяет версию, SHA-256 и заметки к выпуску в новом edit после фиксации. Отчёт со `scope: uncommitted Play edit` означает временное состояние. Если Google требует сохранения с возможной автоматической отправкой ожидающих изменений на ревью, `--allow-automatic-review` применяют после явного согласия владельца. В сохранённом выпуске остаётся `status: draft`. [Черновик выпуска](https://developers.google.com/android-publisher/tracks#draft_releases) · [Фиксация edit](https://developers.google.com/android-publisher/api-ref/rest/v3/edits/commit)

Для полной подготовки материалов и подачи на ревью используйте следующий процесс.

1. Выполните `plan` для проверки локального состава карточки, файлов и покупок. Операция работает без ключа и сети.
2. Выполните `apply` для подготовки карточки и изображений в серверной транзакции Play (edit). Результат содержит идентификатор и срок действия. `upload` добавляет указанный подписанный AAB в тот же edit, сверяет версию и SHA-256 и назначает версию черновику на выбранном треке. На этом этапе карточку и черновик читает API текущего edit. Переключение на другой трек и изменение идентификаторов требуют повторной подготовки. [AAB](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.bundles) · [Черновики релизов](https://developers.google.com/android-publisher/tracks)
3. Выполните `verify`. Операция проверяет заявленные поля и галереи, товары, файл AAB, привязку к треку и release notes. `scope` показывает, прочитаны ли данные текущего edit или снимок зафиксированной конфигурации. Для снимка адаптер создаёт короткоживущий edit и закрывает его после чтения. У Google один активный edit на приложение для каждого API-пользователя. Выделите этой работе отдельный сервисный аккаунт или согласуйте её с другими клиентами. Изменения из Play Console могут аннулировать edit. После истечения срока или параллельных правок повторите `apply`, `upload` и `verify`. [Правила конкурентных изменений](https://developers.google.com/android-publisher/concurrency-considerations)
4. Для обновления опубликованной production-версии откройте **Publishing overview**. Убедитесь, что managed publishing включён и все ожидающие отправки изменения относятся к текущему выпуску. Проверку проведите для конкретного выпуска. Результат запишите в `platforms.google.review`: `{"managedPublishingConfirmed":true,"pendingChangesChecked":true}`. Это подтверждения оператора. Publishing API сохраняет в одной операции также изменения из Console. [Ручная публикация](https://support.google.com/googleplay/android-developer/answer/9859654) · [Поведение commit](https://developers.google.com/android-publisher/api-ref/rest/v3/edits/commit)
5. Выполните `submit`. Адаптер повторно сверяет содержимое, переводит единственный новый черновик в полный production-релиз, валидирует и фиксирует edit. Режим `ERROR_IF_IN_REVIEW` сохраняет уже идущую проверку. Удержание обновления после одобрения обеспечивает настройка **managed publishing** в Console. Результат `submitted` означает, что Google вернул `IN_REVIEW` для этого versionCode. При задержке, отклонении или статусе `NOT_SENT_FOR_REVIEW` откройте Publishing overview и проверьте требуемое действие. После одобрения владелец сам выбирает **Publish changes**. [Состояния релиза](https://developers.google.com/android-publisher/api-ref/rest/v3/applications.tracks.releases)

Для первой публикации в Production используйте экран релиза в Play Console. Managed publishing становится доступен для последующих обновлений. Перед первой отправкой проверьте указанные Play условия выхода после одобрения. Для обновления с активным поэтапным rollout, несколькими активными APK или нестандартной конфигурацией трека адаптер также передаёт управление оператору. У внутреннего тестирования собственные правила доступности. [Первый запуск, внутреннее тестирование и исключения](https://support.google.com/googleplay/android-developer/answer/9859654)

В Console проверьте декларации **App content**, аудиторию, рекламу, доступ для ревьюера, возрастной рейтинг, политику конфиденциальности, категории, страны распространения и цену самого приложения. Ответы зависят от приложения, SDK и практики обработки данных. Раздел **Data safety** поддерживает передачу заполненного CSV через отдельный API. Этот адаптер передаёт заполнение и проверку декларации владельцу. [Декларация Data safety](https://developers.google.com/android-publisher/api-ref/rest/v3/applications/dataSafety)

После отправки `verify --for-review` читает состояние точного `versionCode` на выбранном треке. В отчёте указаны трек, состояние релиза по Play и действия в консоли. Для сохранения отчёта добавьте `--receipt` и путь к новому JSON-файлу.

Состояние транзакции и квитанция об отправке лежат рядом с манифестом в `.vb-transporter/`. Сохраняйте каталог до завершения релиза. Если связь оборвалась во время `submit`, повтор команды сверит квитанцию, версию и состояние релиза. Для повторного запуска используйте тот же манифест, файл AAB и сервисный аккаунт.
