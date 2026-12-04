# App Store Connect

Адаптер работает с конкретным приложением, платформой и маркетинговой версией. Значение `verified` относится к полям манифеста, обработанным файлам и указанной сборке. Решение ревьюера и соответствие деклараций фактическому поведению приложения проверяются отдельно.

## Подключение

1. В App Store Connect откройте **Users and Access → Integrations → App Store Connect API**. Для этого адаптера нужен командный ключ. Для управления версиями и отправки на ревью используйте роль App Manager или Admin с подходящими правами. Если команда ещё не получила доступ к API, запрос оформляет Account Holder. Сохраните скачанный файл `.p8` вне проекта.
2. В приватном профиле заполните `apple.keyId`, `apple.issuerId`, `apple.keyPath`. Укажите абсолютный путь к ключу. Для REST-запросов нужен `openssl` с поддержкой ES256. Команда `connect` проверяет доступ на чтение к выбранному приложению. Ответ 403 при записи требует проверки роли и действующих договоров.
3. Для нового приложения зарегистрируйте Bundle ID в **Certificates, Identifiers & Profiles → Identifiers**. В **Apps → + → New App** укажите платформу, имя, основной язык, Bundle ID и SKU. В манифест внесите `platforms.apple.bundleId` и числовой `appId` из **App Information → Apple ID**. Если `appId` отсутствует, адаптер ищет точное совпадение Bundle ID. Явно указанные `sku` и `primaryLocale` тоже сверяются с карточкой. [Добавление приложения](https://developer.apple.com/help/app-store-connect/create-an-app-record/add-a-new-app/) · [Ключи App Store Connect](https://developer.apple.com/documentation/appstoreconnectapi/creating-api-keys-for-app-store-connect-api)

## Поля в platforms.apple

| Поле | Назначение |
| --- | --- |
| `bundleId`, `appId`, `sku`, `primaryLocale` | Идентификация приложения. |
| `platform`, `version`, `buildNumber` | IOS, MAC_OS, TV_OS или VISION_OS. Версия по умолчанию берётся из `product.version`. Номер сборки равен CFBundleVersion. |
| `primaryCategory`, `secondaryCategory` | ID категорий Apple, например PRODUCTIVITY. Для подкатегорий есть primarySubcategoryOne, primarySubcategoryTwo, secondarySubcategoryOne, secondarySubcategoryTwo. |
| `copyright`, `reviewNotes` | Авторские права для версии и инструкции для App Review. |
| `locales` | Объект с кодами локалей Apple. В каждой локали задаются name, subtitle, privacyUrl, privacyChoicesUrl, description, keywords, promotionalText, supportUrl, marketingUrl, whatsNew, screenshots. Keywords принимает строку с запятыми или список слов. |
| `purchases` | Каталог покупок и материалов для их ревью. Формат ниже. |
| `artifact` | Путь от каталога манифеста к подписанному IPA, для macOS — PKG. |
| `price`, `availability` | Ожидаемые коммерческие настройки приложения. Формат совпадает с одноимёнными полями покупки. Для бесплатного приложения customerPrice равен "0". Адаптер читает текущую базовую цену и территории. Расхождения исправляются в Pricing and Availability. |

Для версии с логином приватный профиль может содержать `apple.reviewContact` с полями `contactFirstName`, `contactLastName`, `contactEmail`, `contactPhone`, `demoAccountRequired`, `demoAccountName`, `demoAccountPassword`. Передайте действующий аккаунт для проверки и воспроизводимый путь к платным функциям. Контакты и пароль передаются непосредственно в App Review Details.

## Локализации и изображения

`apply` создаёт недостающую версию с ручным выпуском, обновляет указанные поля App Information и версии, добавляет локализации. Для кодов языка используйте список Apple. Имя, подзаголовок и URL политики хранятся на уровне App Information. Описание, ключевые слова, маркетинговый текст, ссылки и примечания к выпуску относятся к конкретной версии. Для нового основного языка редактор должен проверить доступность имени и обязательных материалов. [Локализация информации](https://developer.apple.com/help/app-store-connect/manage-app-information/localize-app-information/) · [Метаданные версии](https://developer.apple.com/documentation/appstoreconnectapi/app-store-version-localizations)

В `locales.<locale>.screenshots` ключ обозначает группу устройств. Пути в списке задают порядок показа. Используйте подходящий размер и группу из Apple Asset Library, например `IPHONE_DYNAMIC_ISLAND_LARGE_PROFILE` или `MAC_PROFILE`. Адаптер загружает оригинал, дожидается подтверждения через повторное чтение, прикрепляет его к локализации и сверяет порядок. Если обработка асинхронная, результат будет `partial`. После обработки повторите `apply`, затем `verify`. Группы старого формата, например `APP_IPHONE_67`, обслуживаются API screenshot sets, пока Apple его поддерживает. Ранее добавленные изображения остаются после перечисленных. При лишних размещениях в указанной группе проверка сообщает количество и фактический порядок, а подача требует сверки. Чтобы снять лишнее размещение, откройте **Apps → приложение → версия → Product Page Information → App Previews and Screenshots** и выберите нужную локаль и устройство. [Размеры и правила скриншотов](https://developer.apple.com/help/app-store-connect/reference/screenshot-specifications/) · [App Asset Library](https://developer.apple.com/documentation/appstoreconnectapi/app-asset-library) · [Порядок размещений](https://developer.apple.com/documentation/appstoreconnectapi/placing-assets-on-your-app-store-surfaces)

## Покупки

Для `CONSUMABLE`, `NON_CONSUMABLE` и `NON_RENEWING_SUBSCRIPTION` адаптер создаёт каталог, черновик версии метаданных и локализации. Поля `price` и `availability` позволяют задать начальную цену и доступность нового продукта. Цена указывается в валюте базовой территории. Apple должна предлагать соответствующий ценовой уровень.

```json
{
  "productId": "pro_unlock",
  "type": "NON_CONSUMABLE",
  "referenceName": "Pro unlock",
  "locales": {
    "en-US": { "name": "Pro unlock", "description": "Unlock the Pro tools." },
    "fr-FR": { "name": "Outils Pro", "description": "Débloquez les outils Pro." }
  },
  "reviewScreenshot": "store/review/pro-unlock.png",
  "reviewNotes": "Open Settings, then Pro tools to display this purchase.",
  "price": { "baseTerritory": "USA", "customerPrice": "1.99" },
  "availability": { "territories": ["USA", "FRA"], "availableInNewTerritories": false }
}
```

- **Изображение для ревью.** Откройте реальный экран покупки, где видны предложение и действие покупки. Размер должен соответствовать одному из поддерживаемых приложением экранов. Изображение reviewScreenshot передаётся через отдельное поле Review Information продукта. Проверка сравнивает MD5 исходного файла и состояние COMPLETE у Apple. Если у продукта уже есть другое изображение, замените файл в **Monetization → In-App Purchases → продукт → Review Information**, сохраните и запустите `verify`.
- **Цена и территории.** При существующем расписании или доступности адаптер сравнивает значения. Чтобы изменить коммерческие настройки, откройте **Monetization → In-App Purchases → продукт → Price Schedule / Availability**, задайте базовую территорию, ценовой уровень и страны продаж. Для платных покупок Account Holder принимает **Paid Apps Agreement** и завершает налоговые и банковские разделы Business.
- **Первая покупка.** Apple требует отправить первую покупку каждого нового типа из App Store Connect вместе с новой версией приложения. После `apply` и `upload` выберите точную сборку на странице версии, в разделе **In-App Purchases and Subscriptions** добавьте подготовленные продукты, выберите **Manually release this version**, затем **Add for Review → App Review → Submit to App Review**. Для последующих покупок адаптер может добавить черновики версий покупок в заявку с указанной версией приложения. Подтверждением предыдущего одобрения служит статус APPROVED у продукта того же типа в этом приложении. При отсутствии такого подтверждения используйте консоль. [Подача покупок на ревью](https://developer.apple.com/help/app-store-connect/manage-submissions-to-app-review/submit-an-in-app-purchase/) · [Версии метаданных покупок](https://developer.apple.com/documentation/appstoreconnectapi/working-with-in-app-purchase-versions)
- **Автопродляемые подписки.** В **Monetization → Subscriptions** создайте или выберите группу. Добавьте локализации группы, продукт с точным ID, период, уровень в группе, локализованные названия и описания, цену, территории, инструкции и изображение для ревью. Для первой подписки добавьте её к версии в **In-App Purchases and Subscriptions**. При наличии такого типа в манифесте Apple-адаптер возвращает `blocked` до записи. Проверку и совместную подачу этой версии завершите в консоли. [Настройка подписок](https://developer.apple.com/help/app-store-connect/manage-subscriptions/offer-auto-renewable-subscriptions/)

## Сборка, ревью и статус

Для сохранения черновика со сборкой выполните `release-draft --store apple`. Команда создаёт или открывает указанную версию, записывает «Что нового», передаёт подписанную сборку при необходимости и связывает её с версией после обработки. Результат `partial` содержит доступное состояние Apple. Чтобы продолжить привязку, повторите команду с теми же версией и номером сборки.

1. `upload` принимает уже подписанный файл. Для IPA сверяются Bundle ID, CFBundleShortVersionString, CFBundleVersion и платформа из Info.plist. Доставка использует `xcrun altool --upload-package` из Xcode на macOS. Упаковку и подпись PKG проверяет Apple при доставке. При обрыве соединения откройте **TestFlight → Builds → Build Uploads** и проверьте конкретный номер. Загрузка возвращает управление после приёма Apple. [Доставка сборок](https://developer.apple.com/help/app-store-connect/manage-builds/upload-builds/)
2. `verify` повторно читает значения в App Store Connect и проверяет состояние сборки с указанными платформой, маркетинговой версией и номером. Если она ещё обрабатывается, результат содержит `partial` и, при наличии, ID и состояние доставки.
3. `verify --for-review` читает привязку точной сборки к версии, режим выпуска, территории, заполненность контактов ревью и доступный состав заявки. Поле `unconfirmed` указывает проверки, для которых нужны сведения из консоли, включая опубликованные ответы **App Privacy**. После ручной подготовки можно повторить команду и добавить `--receipt` для сохранения результата. [App Privacy](https://developer.apple.com/help/app-store-connect/manage-app-information/manage-app-privacy/)
4. Перед подачей заполните **General → App Information** (категория, права на контент, возрастной рейтинг), **App Privacy** (фактические данные и SDK), **Pricing and Availability** (цена приложения и страны), **App Review Information** и экспортную декларацию для выбранной сборки. Проверьте договоры, региональные условия и тип распространения. Укажите в метаданных реальные URL. [Обязательные свойства](https://developer.apple.com/help/app-store-connect/reference/app-information/required-localizable-and-editable-properties/) · [Подача приложения](https://developer.apple.com/help/app-store-connect/manage-submissions-to-app-review/submit-an-app/)
5. `submit` повторно проверяет манифест, связывает точную обработанную сборку с версией, устанавливает MANUAL и считывает обе привязки перед отправкой. Чужие элементы в открытом черновике требуют действий в **App Review**. Состав заявки сверяется повторно после добавления элементов. Полученный `submissionId` позволяет найти заявку в консоли. После одобрения ручной выпуск выполняется отдельно в **Apps → приложение → версия → Release This Version**. [Состав и состояние заявки](https://developer.apple.com/documentation/appstoreconnectapi/review-submissions)

Форматы запросов проверены по спецификации App Store Connect API 4.6.1. [OpenAPI Apple](https://developer.apple.com/sample-code/app-store-connect/app-store-connect-openapi-specification.zip)
