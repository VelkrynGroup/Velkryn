# Fragment: сайт-маркетплейс за Stars (юзернеймы, анонимные номера +888, подарки, Premium, реклама)

Отдельный сайт в стиле fragment.com, чёрно-зелёный, работает прямо внутри процесса сервера (рядом с порталом). **Без TON и кошельков** - всё оплачивается Stars с баланса аккаунта
(тот же баланс, что в приложении: Настройки -> Мои Stars). Вход как на портале: код приходит в приложение от системного аккаунта (+ облачный пароль при 2FA).

- **Запуск**: `velkryn/web/fragment.py`, стартует из `__main__.py` (`web_fragment.install(pilt)`). Порт `VELKRYN_FRAGMENT_PORT` (по умолчанию 8082, 0 = выключить), `VELKRYN_FRAGMENT_HOST`,
  `VELKRYN_FRAGMENT_BRAND` (название на сайте). Вне сервера: `python3 -m velkryn.web.fragment`. За reverse proxy с TLS (`VELKRYN_PORTAL_SECURE=1`, `VELKRYN_PORTAL_TRUST_PROXY=1` действуют и тут).
- **Юзернеймы** (`/usernames`, `/username/<name>`): поиск, фильтры, сортировка, фиксированная цена в Stars. Покупка -> сразу назначается на аккаунт или на свой канал / группу; потом можно перенести
  или снять (страница юзернейма -> «Your username»). Выставленные и купленные имена зарезервированы: `db.username_taken` / `db.chat_username_taken` не дают занять их обычным способом (владелец может).
- **Анонимные номера** (`/numbers`, `/number/<888xxxxxxxx>`): после покупки номер можно ввести в приложении; `auth.sendCode` для проданного номера не шлёт код в чат, а кладёт его на сайт
  (страница номера -> «Show login code», код живёт 10 минут). Номер, выставленный, но не купленный, для входа недоступен (`PHONE_NUMBER_INVALID`). Остальные +888 номера работают как раньше.
- **Подарки и Premium** (`/gifts`, `/gift/<id>`, `/premium`): каталог `star_gifts` (редкие с остатком, premium-only, апгрейд), получатель - `@username`, телефон или `me`. Используются те же `gifts.send_gift` /
  `gift_premium_for_stars`, получатель сразу видит сервисное сообщение в чате (push через `pilt.push_to_users`, с реальным pts).
- **Реклама** (`/ads`): спонсорские сообщения (во всех каналах или в одном, `VELKRYN_FRAGMENT_AD_MSG_ALL` / `_AD_MSG_CHANNEL` Stars в день) и продвижение в поиске своего профиля / бота / канала
  (`VELKRYN_FRAGMENT_AD_PEER`). Попадают в те же `sponsored_messages` / `sponsored_peers`, что и `tools/ads_admin.py`; срок истекает автоматически (фоновая задача раз в минуту); просмотры и клики видны в «My ads».
  `VELKRYN_FRAGMENT_ADS_MODERATION=1` - новые объявления ждут `fragment_admin.py ads-approve <id>`.
- **Аккаунт** (`/account`): баланс, мои юзернеймы / номера / реклама, последние транзакции (в приложении они видны как «unsupported peer» с названием покупки).
- **Управление**: `tools/fragment_admin.py` (`username-add/import/price/remove/list`, `number-add/gen/price/remove/list`, `ads-list/approve/reject`, `stats`, `demo` - наполнить магазин образцами).
  Пополнение Stars как раньше (`tools/stars_admin.py credit`, store_receipts).
- **Безопасность**: CSRF-токен и проверка Origin на всех POST, CSP без inline-кода (`script-src 'self'`, `style-src 'self'`), rate limit на покупки / отправки / код номера, все значения экранируются.
  Покупка атомарна: условный `UPDATE ... WHERE status='sale'` -> списание; второй покупатель получает «already sold».
- **Изменённые файлы**: `web/portal.py` (подключаемый dispatcher, `login_redirect`), `db.py` (резерв имён), `methods/auth/auth.py` (хук +888 в `auth.sendCode`), `__main__.py` (запуск).

---

# Слои 215, 217, 218, 219 (вниз, продолжение 214 / 216 / 220)

Раньше 215 обслуживался схемой 214, а 217..219 - схемой 216 (best effort): клиенту 218 уходили формы 216 (`starGift`, `messageActionStarGift`, аукционы без нужных
полей), а запросы 218/219 с «чужими» id (`messages.forwardMessages` 218, `inputInvoiceStarGiftAuctionBid` 218, `inputInvoiceStarGiftAuctionUpdateBid`) не декодировались.
Теперь у каждого слоя 214..222 свой оверлей, как у 216 / 220 / 221 / 222.

- **Схемы**: `tl_schemas/api_layer_{215,217,218,219}.tl` (полные схемы слоёв). `tools/gen_layers.py` ищет `api_layer_N.tl` в `tl_schemas/`, затем в корне; `DOWN_LAYERS` = 222, 221, 220, 219, 218, 217, 216, 215, 214.
- **Оверлеи**: `tools/resources/layer{215,217,218,219}.tl` (записи слоя, id которых отличается от `api.tl`) -> `velkryn/tl/generated/layer{215,217,218,219}_tl.py` (`python3 tools/gen_layers.py`, проверка: `--check`).
  `NEW_NAMES` каждого слоя - только то, что он добавил к предыдущему (215: 4 имени, 217: 13, 218: 21, 219: 13); для 214 / 216, чьих полных схем в архиве нет, имена восстанавливаются из их оверлеев.
- **`tl/generated/__init__.py`**: оверлеи регистрируются от СТАРЫХ слоёв к новым - общий для нескольких слоёв constructor id получает `layer` самого старого из них. Это нижняя граница, которую
  `Client._layer_hint` использует для вывода слоя клиента (раньше клиент 215 мог быть «повышен» до 219 по id запроса). `OLD_NEW_NAMES` теперь для 215..223 без пересечений (`min_layer_of` / `updates_for_layer`).
- **`tl/layers.py`**: `effective_layer` для 214..222 возвращает сам слой (раньше 215 -> 214, 217..219 -> 216); `_variant_for` берёт варианты из оверлея слоя; `SUPPORTED_LAYERS` дополнен.
  Формы для 215: как у 216 (`months`, `stories_max_id` int, `todoCompletion.completed_by` int, плоский `updateGroupCallMessage`) + каналные forum topics (`channels.*ForumTopic`, `updateChannelPinnedTopic(s)`, `account.updateColor` с int-цветом);
  `stories.getPeerMaxIDs` для 215 отдаёт `Vector<int>`.
  218 / 219: `webPageAttributeStarGiftAuction` получает обязательные `center_color` / `edge_color` / `text_color`; 218: `inputInvoiceStarGiftAuctionUpdateBid` при декодировании превращается в
  `inputInvoiceStarGiftAuctionBid{update_bid=true}` (хендлер `gift_market.bid_spec` не менялся), в том числе внутри `payments.getPaymentForm` / `sendStarsForm`.
- **`tl/tl.py`**: поля, которых нет в форме старого слоя, отдаются хендлерам как `None` / `False` для 214..222 (раньше только 214, 216, 220..222).
- **Тесты**: `tools/tests/test_layer215_219_smoke.py` (96 проверок: все id схем 215/217/218/219 известны и дают канонические имена, формы `starGift` / `messageActionStarGift` / `forwardMessages` / аукционов по слоям,
  UpdateBid, round-trip объектов на каждом слое, фильтрация обновлений, 224+ и classic не затронуты). `test_layer214_smoke`, `test_layer220_216_smoke`, `test_layer222_221_smoke` обновлены (ожидания `effective_layer`, `min_layer_of`;
  отсутствующие `api_layer_N.tl` пропускаются, а не роняют тест).
- Аукционы (218) и пасскеи (219) как методы сервера уже были в классической схеме и в хендлерах - менялись только формы на проводе.
- Известный посторонний сбой: `test_import_assets_smoke.py` падает и на исходном архиве (не из-за этих слоёв).

---

# Исправления по результатам tools/stars_gifts_stand.py (Stars / подарки)

- **`payments.getStarsStatus`** (`__main__.py`): теперь учитывает `peer`. Чужой пользователь / не свой бот / канал без прав -> `PEER_ID_INVALID` (раньше `peer` игнорировался). Хелпер `payments.account_for(me, peer)`.
- **`payments.refundStarsCharge`**: если у бота не хватает Stars на возврат -> `BOT_BALANCE_TOO_LOW` (раньше баланс бота уходил в минус, пользователь получал Stars из воздуха).
- **Платные сообщения** (`paid_messages.py`): отправки одного пользователя адресату с ценой выполняются под per-sender lock (проверка цены/баланса -> отправка -> списание атомарны; раньше параллельные сообщения шли бесплатно из-за временного контакта или тратили одни и те же Stars). `refund()` пропускает платежи, которые получатель уже потратил (раньше баланс получателя уходил в минус, а отправитель получал Stars назад).
- **Premium нескольким получателям** (`gifts.do_premium`): все получатели проверяются (бот / удалён / заблокировал плательщика) ДО списания и выдачи - операция всё-или-ничего.
- **Форма оплаты** (`gifts.pay_gift_form`): сумма в форме фиксируется; если к моменту `sendStarsForm` цена изменилась (владелец поднял цену лота resale) -> `FORM_PRICE_CHANGED`, списания нет.
- **Блокировки**: `transferStarGift` / инвойс transfer / offer (`_unique_for_move`), покупка resale в подарок (`buy_resale`) и ставка аукциона в пользу другого (`gift_market.bid_spec/place_bid`) -> `USER_IS_BLOCKED`, если получатель заблокировал отправителя.
- `tools/stars_gifts_stand.py`: персональный `access_hash` (HMAC по зрителю) вместо `users.access_hash`, исправлены INSERT в `addr_collision`, `BOT-INV-STARS` (store-only форма), подсчёт `SUPPLY-4`, `TR-HASH` (адресат без связи), снятие блока после `TR-BLOCK-BYPASS`. Прогон: FAIL=0.

---

# Слой 214 (вниз, продолжение 220 / 216)

Источник: `api_layer_214.tl` (в корне). Дельта - `tools/resources/layer214.tl` (56 типов + 19 методов) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer214_tl.py` (тот же механизм, что у 222-216: оверлей = все конструкторы, чей id отличается от классической схемы; для клиента 214 берётся вариант из него, иначе классический). Слой 215 обслуживается схемой 214, 216..219 - схемой 216.

- **Старые методы форумов**: в 214 темы форума жили в `channels.createForumTopic / getForumTopics / getForumTopicsByID / editForumTopic / updatePinnedForumTopic / reorderPinnedForumTopics` (`InputChannel`). Они регистрируются под своими именами (их нет в классической схеме), а `layers.normalize_decoded` при декодировании превращает их в `messages.*ForumTopic*` с `peer:InputPeer` - обработчики прежние. Обратно: `updatePinnedForumTopic(s)` для 214 уходят как `updateChannelPinnedTopic(s)` (`channel_id`).
- Остальные запросы 214: `account.updateColor` (`color:int` + `background_emoji_id` -> `PeerColor`), `account.getUniqueGiftChatThemes` (`offset:int` -> строка); `contacts.addContact` без `note`, `phone.toggleGroupCallSettings` без новых полей - отсутствующие поля = `None`.
- Ответы/объекты: `account.chatThemes.next_offset` строка -> int (нечисловой отбрасывается); `forumTopic` без `peer`/`title_missing`, `messages.messages*` без `topics`, `starGiftUnique` / `savedStarGift` / `messageActionStarGiftUnique` старых форм, `updateUserTyping` / `updateReadHistoryInbox` без `top_msg_id`, `auth.sentCodePaymentRequired` без `currency`/`amount`; всё из оверлея 216 (`months`, `stories_max_id:int`, ...) действует и для 214.
- Новее 214 (появилось в 215..216: форумные методы `messages.*`, `updateGroupCall(Encrypted)Message`, `sendGroupCall(Encrypted)Message`, `peerColorCollectible`, `messageActionSuggestBirthday`, `sendMessageTextDraftAction`, ...) - в `OLD_NEW_NAMES[216]`: апдейты отфильтровываются, `messageAction*` -> `messageActionEmpty`, `sendMessageTextDraftAction` -> `sendMessageTypingAction`, `peerColorCollectible` -> `peerColor`.
- `OLDEST_LAYER = 214`; ниже 214 - классика, как и раньше. Тест `tools/tests/test_layer214_smoke.py`.

---

# Слои 220 и 216 (вниз, продолжение 222 / 221)

Источники: `api_layer_220.tl`, `api_layer_216.tl` (в корне). Дельты - `tools/resources/layer220.tl` (33 типа + 2 метода: `message` без `summary_from_language`, `messageMediaDice` без `game_outcome`, плюс всё из 221-оверлея: `keyboardButton*` без `style`, `starGiftAttribute*` с `rarity_permille`, `chatParticipant*`, `channelParticipant*`, `urlAuthResult*`, ...) и `layer216.tl` (46 типов + 10 методов: ещё `user` / `channel` с `stories_max_id:int`, `messageActionGiftPremium/GiftCode` и `payments.checkedGiftCode` с `months`, `todoCompletion.completed_by:long`, плоский `updateGroupCallMessage`, `updateGroupCall.chat_id`, `inputPhoneContact` без `note`, `groupCall*`, `starGift`, `messages.sendMessage/sendMedia/forwardMessages/editMessage` без `schedule_repeat_period`, `phone.*`, `stories.getPeerMaxIDs`) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer220_tl.py`, `layer216_tl.py`. Каждый оверлей - это ВСЕ конструкторы, чей id отличается от классической схемы, поэтому для слоя 220 / 216 берётся вариант только из его оверлея (иначе - классический). Все id регистрируются (алиасы `<имя>_L220` / `<имя>_L216` или отдельные записи в `MAP`), декодирование не зависит от слоя, обработчики видят каноническое имя (поля, которых нет в старом варианте, = `None`/`False`).

- `velkryn/tl/layers.py`: `effective_layer(220) = 220`, `effective_layer(216..219) = 216` (217-219 отдельных схем не имеют - обслуживаются схемой 216), всё ниже 216 - классика. `OLD_NEW_NAMES` теперь с корзинами 220 (появилось в 217..220: пасскеи, аукционы подарков, live-истории, `groupCallMessage`, ...), 221 (emoji game, `summarizeText`, ...), 222, 223: апдейты новее слоя клиента отфильтровываются, сервисные сообщения (`messageAction*`) заменяются на `messageActionEmpty`, `messageMediaVideoStream` -> `messageMediaUnsupported`, `webPageAttributeStarGiftAuction` -> `webPageAttributeTheme`.
- Перекодирование для 216 (`_adapt_216`): `days` -> `months` (по 30,4 дня) в `messageActionGiftPremium`, `messageActionGiftCode`, `payments.checkedGiftCode`; `RecentStory` -> `max_id` (int) в `user.stories_max_id` / `channel.stories_max_id`; `todoCompletion.completed_by` Peer -> id; `updateGroupCall.chat_id` из `peer`; `updateGroupCallMessage` в плоском виде (`from_id`, `random_id`=id сообщения, `message`). Результаты (`adapt_result`): `stories.getPeerMaxIDs` -> `Vector<int>`, `phone.sendGroupCallMessage` -> `Bool` (для 216). `rarity` -> `rarity_permille` для 216 и 220 (как для 221).
- `tools/gen_layers.py`: `DOWN_LAYERS = (222, 221, 220, 216)`; если исходной схемы (`api_layer_222.tl` / `api_layer_221.tl`) нет в поставке, оверлей не перегенерируется (остаётся прежний файл). `velkryn/tl/tl.py`: подстановка `None` для отсутствующих полей теперь и для слоёв 216 / 220.
- Тест `tools/tests/test_layer220_216_smoke.py` (все id из обеих схем, кодирование/декодирование по слоям, перекодирование полей, фильтрация новых объектов, результаты методов); `test_layer222_221_smoke.py` пропускает проверку id, если `api_layer_222/221.tl` не лежат в корне. Весь набор тестов проходит.

---

# Слои 222 и 221 (вниз от классической схемы 223)

Источники: `api_layer_222.tl`, `api_layer_221.tl` (в корне). Дельты - `tools/resources/layer222.tl` (5 типов: `chatParticipant*`, `channelParticipant*`) и `layer221.tl` (31 тип: ещё `keyboardButton*` без `style`, `starGiftAttribute*` с `rarity_permille`, `savedStarGift`, `starGiftUnique`, `messageActionStarGiftUnique`, `urlAuthResult*`) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer222_tl.py`, `layer221_tl.py`. В отличие от оверлеев 224+ это варианты "назад": клиент слоя 222 получает старые id (`<имя>_L222`), клиент 221 - `<имя>_L221` (для неизменившегося с 222 - 222-вариант). Id, которые классическая схема уже знала (`chatParticipant#c02d4007`, `channelParticipant#cb397619`, ...), регистрируются как алиасы в `NAME_MAP`, остальные добавляются в `MAP`; декодирование работает без знания слоя, обработчики видят каноническое имя (отсутствующие в старом варианте поля = `None`/`False`).

- `velkryn/tl/layers.py`: `effective_layer(222) = 222`, `effective_layer(221) = 221` (223 и неизвестные слои, как и раньше, - классика; всё ниже 221 - тоже классика). Для 221 `starGiftAttribute{Model,Pattern,Backdrop}.rarity` -> `rarity_permille` (по `permille` или по именованной редкости), `urlAuthResultAccepted.url` по умолчанию `""`. Новое для 222+ (`messageActionChangeCreator`, `messageActionNewCreatorPending`) для 221 заменяется на `messageActionEmpty`; для 222 то же сделано с тем, что появилось в 223 (`updateChatParticipantRank` и `messages.editChatParticipantRank` - только апдейт отфильтровывается).
- `velkryn/server.py`: `_payload_for_layer` убирает `updateStarGiftCraftFail` для слоя < 222 (и rank-апдейт для < 223, как раньше).
- Тест `tools/tests/test_layer222_221_smoke.py` (все id из обеих схем декодируются, перекодирование по слоям, фильтрация апдейтов); в `test_layers_smoke.py` ожидание для 222 обновлено (теперь свой оверлей). Весь набор тестов проходит.

---

## Производительность и «часики» (2026-11-15)

Симптомы: список подарков и истории грузятся десятки секунд (хендлеры при этом отрабатывают за единицы мс), боты отвечают долго, сообщение висит на часиках до перезахода в чат.

1. **icecream на каждом исходящем пакете.** `ic("SENDING", objects)` форматировал и подсвечивал (Pygments) весь объект, включая байты файлов (чанк истории/стикера подарка), и печатал в терминал. Теперь `ic` выключен (`VELKRYN_IC=1` вернёт), лишний `ic(len(result))` убран. Детальный трейс пакетов - только при `VELKRYN_TRACE=1` и печатает лишь имена конструкторов. Логи по умолчанию INFO (`VELKRYN_LOG_LEVEL=DEBUG`).
2. **Ожидание бота блокировало соединение.** Хендлеры, ждущие ответ бота (callback-кнопки, inline-запросы, shipping/pre-checkout, join-guard, bots.sendCustomRequest), держали приёмный цикл до `BOT_TIMEOUT`, всё остальное на сокете (в т.ч. отправка сообщений) стояло в очереди. Теперь они зовут `velkryn/utils/lane.wait_external`, отдают «полосу» соединению и досчитываются в фоне; остальные запросы по-прежнему строго по порядку.
3. **Часики.** При отправке в личный чат другие сокеты той же сессии получали push с самим сообщением раньше RPC-ответа, клиент не подтверждал отправку; после переоткрытия чата срабатывал дедуп по random_id (без push) и всё «чинилось». `push_to_users(exclude_client=...)` теперь по умолчанию исключает и сиблинг-сокеты того же auth_key (`exclude_same_session=False` - вернуть старое).
4. **push_to_users**: получатели обслуживаются параллельно, порядок на одно соединение сохраняется, зависший сокет задерживает отправителя не более `VELKRYN_PUSH_GRACE` (0.5 с) вместо 5 с на каждый.
5. **Подарки**: `getSavedStarGifts` читает полные строки только для запрошенной страницы, коллекции - одним запросом, `owned_accounts` - одним запросом вместо запроса на каждого бота сервера, индекс `saved_gifts(gift_id, is_unique, resell_stars)`.
6. Тест `tools/tests/test_perf_lane_smoke.py`.

# Layer 233 (223 + 224 + 225 + 227 + 228 + 229 + 231 + 232 + 233 на одном порту)

Источник: `api_layer_233.tl` (в корне; он же `api_layer233.tl`). Дельта над 232 (`tools/resources/layer233.tl`, 28 определений: 1 изменённое + 27 новых) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer233_tl.py`. Клиент слоя >= 233 получает варианты 233, 232 - 232 и т.д. (`velkryn/tl/layers.py`, `LATEST_LAYER = 233`). `test_schema_matches_official.py` сверяет с `api_layer_233.tl`. Флаги `channel.forum_sidebar` и `user.bot_forum_sidebar` добавлены в схему на месте (`layer232.tl` / `layer229.tl`: id конструкторов не менялись).

**Изменённое:** `channels.toggleForum(sidebar)` (новый id; `tabs` / `sidebar` сохраняются в `chats.forum_tabs / forum_sidebar` и отдаются в `channel.forum_tabs / forum_sidebar`).

**Новое в 233 (`velkryn/methods/messages/layer233.py`) - всё реализовано, заглушек нет:**
- **Виджеты ботов** (HTML-мини-приложение внутри сообщения): `inputMediaWidget` / `inputMediaWidgetId` (через `messages.sendMedia`, `sendMultiMedia` и inline-результаты) -> `messageMediaWidget` (HTML в `payload`, размер, `public_data` + hash, `chat_data`, `widget_id` для shared-виджетов, `is_copy`, `can_query`, `background_query`). Shared-виджет хранится один раз (таблица `widgets`), каждое сообщение с ним - копия со своим `chat_data`. Слать виджеты может бот (или пользователь, выбравший inline-результат бота).
- **Inline**: `inputBotInlineMessageWidget` / `WidgetId` -> `botInlineMessageWidget` (старым слоям уходит как обычный текстовый результат).
- **Запросы виджета к боту**: `messages.getBotWidgetQueryAnswer` / `setBotWidgetQueryAnswer` (типы `widgetQueryTypeData` (в т.ч. `with_wallet` - карточка кошелька пользователя), `SignData`, `SentTransaction`); бот получает `updateBotWidgetQuery` / `updateInlineBotWidgetQuery` / `updateBotWidgetCopyQuery`, ответ ждётся как у callback-запросов (`VELKRYN_BOT_TIMEOUT`, полоса соединения освобождается).
- **Данные**: `messages.editMessageWidgetData` / `editInlineBotMessageWidgetData` (-> `updateMessageWidgetData`), `messages.editWidgetData` + `getWidgetPublicData` (hash / `widgetPublicDataNotModified`, период обновления).
- **Расшифровка файла**: `messages.transcribeAudioFile` (тот же подключаемый движок, что у `transcribeAudio`; если движок отвечает дольше 5 с - сразу `pending`, текст приходит `updateTranscribedAudioFile`), `messages.getTranscriptionLangs` (`VELKRYN_TRANSCRIBE_LANGS`).
- **`updateEditForumTopic`**: рассылается участникам форума после `messages.editForumTopic`.
- Старые слои: `messageMediaWidget` -> `messageMediaUnsupported`, виджетные update-ы не отправляются клиентам < 233.
- Env: `VELKRYN_WIDGET_MAX_HTML` (262144), `VELKRYN_WIDGET_PERIOD` (300).
- Защита (аудит): shared-виджет по `widget_id` может слать только владелец-бот (или пользователь через inline-результат этого бота); одинаковые приватные виджеты дедуплицируются, квота shared-виджетов на бота (`VELKRYN_WIDGET_MAX_SHARED`, 1000); не более 20 одновременных запросов виджета на пользователя; `transcribeAudioFile` не берёт чужие загрузки и ограничен 4 параллельными задачами; `toggleForum(enabled=false)` сбрасывает tabs/sidebar; inline-контекст бота привязан к запросу самого пользователя.
- Тест: `python3 tools/run_tests.py layer233` (`tools/tests/test_layer233_smoke.py`); `test_layer232_smoke` / `test_schema_matches_official` обновлены под 233.

---

# Layer 232 (223 + 224 + 225 + 227 + 228 + 229 + 231 + 232 на одном порту)

Источник: `api_layer_232.tl` (в корне). Дельта над 231 (`tools/resources/layer232.tl`, 31 определение: 7 изменённых + 24 новых) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer232_tl.py`. Клиент слоя >= 232 получает варианты 232, 231 - 231 и т.д. (`velkryn/tl/layers.py`, `LATEST_LAYER = 232`). `test_schema_matches_official.py` сверяет с `api_layer_232.tl` (2576 определений совпадают). `updates.getDifference#19c2f763` уже был в api.tl - отдельного варианта не нужно.

**Изменённые (обработчики прежние):**
- `payments.getStarGiftWithdrawalUrl`: `password:InputCheckPasswordSRP` -> `tmp_password:bytes` (новый id; обработчик пароль не использовал).
- `channel.pinned_msg_id`, `channelFull.share_theme`, `userFull.wallet_card / share_theme`, `messageReplyHeader.quote_rich`, `inputReplyToMessage.quote_rich`, `wallet.nftItem.gift`: новые необязательные поля (`EXTRA_FIELDS`, не выставляются).

**Новое в 232 (`velkryn/methods/messages/layer232.py`) - всё реализовано, заглушек нет:**
- `contacts.exportNoPaidMessagesToken` / `importNoPaidMessagesToken`: токен (постоянный или временный, `VELKRYN_NOPAID_TTL`, по умолчанию сутки, одноразовый) позволяет писать владельцу бесплатно; импорт добавляет запись в `no_paid_exceptions`, в диалог идёт сервисное сообщение `messageActionNoPaidMessagesTokenUsed` (таблица `no_paid_tokens`; ссылка вида `https://t.me/nopaid/<токен>` как у `t.me/contact/<токен>`, хост - `VELKRYN_TME`).
- `messages.setShareTheme` / `getShareThemeBackdrops`: тема «карточки профиля» для себя или канала (по умолчанию / эмодзи+фон / уникальный подарок), встроенный список из 12 фонов с hash -> `shareThemeBackdropsNotModified`; тема отдаётся в `userFull.share_theme` / `channelFull.share_theme` (таблица `share_themes`, обёртки над `users.getFullUser` / `channels.getFullChannel`).
- `payments.withdrawStarGift / depositStarGift / displayStarGift / deleteStarGift` (кастодиальная модель): вывод требует включённую 2FA и живой `tmp_password` из `account.getTmpPassword` (теперь выданные пароли хранятся в `tmp_passwords`; без 2FA - `PASSWORD_MISSING`, неизвестный/просроченный - `TMP_PASSWORD_INVALID`); уникальный подарок становится NFT во внутреннем TON-кошельке (`wallet_nfts.gift_row`, `saved_gifts.withdrawn`; пока он выведен, его нельзя отправить/продать), `keep_on_profile` оставляет его на профиле. `depositStarGift` отдаёт настоящее тело перевода NFT (TEP-62, BOC) и сумму TON (`VELKRYN_GIFT_DEPOSIT_FEE`, по умолчанию 50000000 нанотон), адрес депозита - `VELKRYN_GIFT_DEPOSIT_ADDRESS` (иначе выводится детерминированно). Подарок возвращается только когда клиент отправит подписанное сообщение кошелька с этим переводом через `toncenter.performApiRequest` (`sendBoc` / `sendBocReturnHash` / v3 `message` перехватываются: проверяются подпись, `valid_until`, повтор, баланс, сумма и токен в forward payload; прочие сообщения уходят на toncenter как раньше). В истории кошелька - `walletTransactionPeerTelegramGift`. `display` снова показывает подарок в профиле, `delete` сжигает подарок и NFT.
- `wallet.setCardStickers`: стикеры (NFT из кошелька, координаты) и фон-NFT карточки кошелька (таблица `wallet_cards`), отдаётся в `userFull.wallet_card`; `wallet.getNfts` теперь заполняет `wallet.nftItem.gift` для NFT-подарков.
- Новые типы (`shareTheme*`, `wallet.card*`, `exportedNoPaidMessagesToken`, `messageActionNoPaidMessagesTokenUsed`, `walletTransactionPeerChannel/TelegramGift`, ...) зарегистрированы для кодирования/декодирования.
- Тест: `python3 tools/run_tests.py layer232`.

---

# Layer 231 (223 + 224 + 225 + 227 + 228 + 229 + 231 на одном порту)

Источник: `api_layer_231.tl` (в корне). Дельта над 229 (`tools/resources/layer231.tl`, 92 определения: 7 изменённых + 85 новых) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer231_tl.py`. Клиент слоя >= 231 получает варианты 231, 229 - 229 и т.д. (`velkryn/tl/layers.py`, слой 230 обслуживается схемой 229). `test_schema_matches_official.py` сверяет с `api_layer_231.tl` (2552 определения совпадают). `updates.getDifference#19c2f763` уже был в api.tl - отдельного варианта не нужно.

**Изменённые (обработчики прежние/доработаны):**
- `auth.initFirebasePnvLogin` (+`except_ids`), `messages.acceptUrlAuth` (+`tonconnect_session`), `bots.checkUsername` (+`additional`): новые id, работают как раньше (новые необязательные поля игнорируются).
- `bots.setCustomVerification.custom_description`: теперь `TextWithEntities` - обработчик берёт `.text`.
- `botVerification.description` / `botVerifierSettings.custom_description`: `TextWithEntities` (обработчики строят строку; для клиентов >= 231 `_adapt_231` оборачивает её в `textWithEntities`, старые слои получают строку).
- `urlAuthResultRequest` (+`request_wallet`, `tc_session_id`, `tc_client_id`) - новый id, поля не выставляются.
- `username.deletable/expired` - поля внесены на месте (api.tl / api_tl.py).

**Новое в 231 (`velkryn/methods/messages/layer231.py`): все 85 определений реализованы, заглушек не осталось.**
- Этап 3, последние 13: `wallet.replaceWallet` (новый/импорт кошелька, пароль 2FA если задан), `wallet.getBackupHolderDcs / enableBackup / disableBackup / exportSecretPhrase / fetchEncryptedSecretPhrasePart` (части фразы приходят от клиента уже зашифрованными, сервер хранит их как есть; токен экспорта 5 минут, одноразовый), `wallet.sendTransfer` (внутренний перевод между кошельками; полезная нагрузка - JSON `{"amount": нанотон, "comment": ...}` или 8 байт big-endian; комиссия `VELKRYN_WALLET_FEE`, идемпотентно по `random_id`), `wallet.getGaslessInfo` (`VELKRYN_GASLESS`, `VELKRYN_GASLESS_PER_DAY`, `VELKRYN_GASLESS_MIN`, `VELKRYN_GASLESS_RELAYER`), `wallet.getExistingWaltBalance` (таблица `wallet_legacy_balances`, `VELKRYN_LEGACY_WALLET_URL`), `wallet.getNfts` (таблица `wallet_nfts`), `toncenter.performApiRequest` (прокси на `VELKRYN_TONCENTER_URL`, ключ `VELKRYN_TONCENTER_KEY`, только `/api/v2|v3/`), `toncenter.getStreamingUrl` (`VELKRYN_TONCENTER_WS`), `payments.createOnrampSession` (нужен `VELKRYN_ONRAMP=1` и `VELKRYN_ONRAMP_URL`; сессии в `onramp_sessions`, платёж проводит оператор).
- Формат TON: `velkryn/wallet_core.py`. `sendTransfer` принимает настоящий BOC (подписанное внешнее сообщение кошелька v3 / v4R2 / v5R1): разбор ячеек, проверка ed25519-подписи по ключу кошелька (если ключ задал клиент), срок `valid_until`, защита от повтора по хэшу тела, адрес получателя и сумма берутся из сообщения; сообщения на адрес релея (gasless) не тарифицируются. Старый внутренний формат (JSON / 8 байт) тоже принимается. `walletOwnershipProof` проверяется криптографически (ton-proof-item-v2 по TON Connect, payload из живого `getProofChallenge`, одноразово); адрес кошелька = friendly-адрес от sha256(публичный ключ). `inputWalletNew`: ключ хранит сервер, подпись переводов такого кошелька не проверяется.
- Onramp: страница оплаты во встроенном портале `/onramp?s=<session>` (если не задан `VELKRYN_ONRAMP_URL`; публичный адрес `VELKRYN_PORTAL_URL`). Зачисление: webhook `POST /onramp/webhook` (form: `session_id`, `status=paid`, `sig=HMAC-SHA256(VELKRYN_ONRAMP_SECRET, "session_id:status")`) или кнопка на странице при `VELKRYN_ONRAMP_AUTOCONFIRM=1` (для тестовых серверов). Зачисление идемпотентно, в истории - `walletTransactionPeerOnramp`.
- Тесты: `test_layer231_smoke` (BOC v4R2/v5R1, подписи, повтор, ton-proof, onramp), `test_onramp_portal_smoke`.
- Этап 2, реально: `auth.cancelWebTokenAuthorization` (удаляет веб-токен своего пользователя), `payments.getCurrencyRates` (цена 1 TON в валютах, `VELKRYN_TON_USD`, по умолчанию 3.0), `payments.getOnrampProviders / getOnrampBaseCurrencies / getOnrampAvailability / getOnrampLimits / getOnrampQuote` (выключено, пока не задан `VELKRYN_ONRAMP=1`; комиссия 2%; `createOnrampSession` остаётся заглушкой - платёжного провайдера нет), `wallet.getState / getUserAddresses / getTransactions / getTransactionsByIDs / getTransactionsByMsgHash` (таблицы `wallet_accounts`, `wallet_transactions`; записи вносит оператор), `wallet.getProofChallenge` (хранится, 5 минут, домен `VELKRYN_WALLET_DOMAIN`).
- Реально: `bots.addUsername` / `bots.removeUsername` (`bots.py`: доп. @username бота, до 10, проверка формата/занятости; основной не удаляется; `username.deletable` для неосновных), `wallet.tonConnect*` (9 методов: `CreateSession`, `RegisterKey`, `SubmitConnectResult` с проверкой challenge, `NextEventId`, `GetSessions`, `CloseSession`, `GetPending`, `ClaimRequest`, `SubmitResponse`; таблицы `ton_connect_sessions` / `ton_connect_requests`, манифест не скачивается - имя берётся из хоста URL; запросы в очередь кладёт мост dapp).
- Заглушки (остаток): `toncenter.*`, `payments.createOnrampSession`, `wallet.exportSecretPhrase / fetchEncryptedSecretPhrasePart / replaceWallet / enable/disableBackup / getBackupHolderDcs / sendTransfer / getGaslessInfo / getExistingWaltBalance / getNfts`.
- `payments.getCurrencyRates / getOnramp* / createOnrampSession`, `toncenter.*`, `wallet.*` (TON-кошелёк, TON Connect): пустые списки / `walletStateEmpty` / нулевые значения; вызовы, которым нужен реальный кошелёк (`sendTransfer`, `exportSecretPhrase`, `createOnrampSession`, ...), отвечают `WALLET_UNAVAILABLE`.
- Новые типы (`wallet*`, `onramp*`, `tonConnect*`, `messageActionGramTransfer`, `updateWallet*`, `messageEntityTonAddress`, ...) зарегистрированы для кодирования/декодирования.
- Тест: `python3 tools/run_tests.py layer231`; весь набор - без падений (в тестах 227/229/bots обновлены ожидания: слой 300 -> 231, +2 метода bots.*).

---

# Layer 228 (223 + 224 + 225 + 227 + 228 на одном порту)

Источник: `api_layer_228.tl` (в корне). Дельта над 227 (`tools/resources/layer228.tl`, 53 определения: 11 изменённых + 42 новых) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer228_tl.py`. Клиент слоя >= 228 получает варианты 228, 227 - 227 и т.д. (`velkryn/tl/layers.py`). Изменения без смены id внесены на месте: `chatAdminRights/chatBannedRights.manage_linked_peers`, `webViewResultUrl.same_origin`, `channels.getAdminedPublicChannels.for_community_peer` (api.tl / api_tl.py), `messageReplyHeader.reply_to_ephemeral` (layer224.tl). `test_schema_matches_official.py` сверяет с `api_layer_228.tl`.

**Изменённые (обработчики прежние, адаптация в `tl/layers.py`):**
- `account.toggleWebBrowserSettingsException`: теперь возвращает `Updates` (для клиентов >= 228 `adapt_result` оборачивает старый `Bool`).
- `messages.searchGlobal`: новый параметр `community` (пока игнорируется).
- `messages.chatInviteJoinResultWebView`: `webview:WebViewResult` вместо `url/query_id` (`_adapt_228`).
- `draftMessage.rich_message`: теперь разобранный `RichMessage` (`rich_message.input_to_rich_tl`).
- `inputRichMessageHTML/Markdown`: `photos/documents/users` -> `files:Vector<InputRichFile>` (`parse_input` понимает `inputRichFilePhoto/Document`).
- `channel.linked_community_id`, `botCommand.ephemeral`, `pageBlockOrderedList (start/type/reversed)`, `pageListOrderedItem*` (`value/type`, `num` необязательный): необязательные поля, проходят через `EXTRA_FIELDS` / `ENCODE_DEFAULTS`.

**Новое в 228 (`velkryn/methods/messages/layer228.py`): 6 из 13 методов реализованы по-настоящему, 7 - заглушки.**
- Реально: `messages.getRichMessage` (сообщение по peer+id с проверкой принадлежности диалогу), `messages.translateRichMessage` (переводит текстовые узлы rich-блоков сообщений по id или входного `InputRichMessage`; нужен переводчик, как у `translateText`, иначе `TRANSLATION_UNAVAILABLE`), `messages.composeRichMessageWithAI` (proofread / emojify / перевод / тон по текстовым узлам через `textai`).
- Реально: `ephemeral.sendMessage` (только бот; сообщение видит один получатель, хранится в `ephemeral_messages`, не попадает в историю; получателю уходит `updateNewEphemeralMessage`), `ephemeral.deleteMessage` (бот или получатель; другой стороне `updateDeleteEphemeralMessages`), `ephemeral.reportMessage` (жалоба получателя в `ephemeral_reports`).
- Заглушки: `communities.*` (9 методов: пустые списки / `boolTrue` / пустые `updates`) и `ephemeral.getCallbackAnswer`.
- Новые типы (`community*`, `textDiff`, `updateEditEphemeralMessage`, ...) зарегистрированы для кодирования/декодирования.
- Тест: `python3 tools/run_tests.py layer228`; весь набор - без падений.

---

# Layer 227 (223 + 224 + 225 + 227 на одном порту)

Источник: `layer_227.tl`. Дельта над 225 (`tools/resources/layer227.tl`, 67 определений) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer227_tl.py`. Клиент слоя >= 227 получает варианты 227, 225-226 - 225, и т.д. (`velkryn/tl/layers.py`). Изменения без смены id внесены на месте: `user.bot_guard`, `pageBlockPhoto/Video.spoiler` (api.tl), `messageReplyHeader` без `reply_to_ephemeral` (layer224.tl). Тест `test_schema_matches_official.py` теперь сверяет с `layer_227.tl`.

**Изменённые методы (работают полностью, обработчики прежние):**
- `messages.importChatInvite`, `channels.joinChannel`: в 227 возвращают `messages.ChatInviteJoinResult`; для клиентов >= 227 ответ оборачивается в `messages.chatInviteJoinResultOk` (`layers.adapt_result`, вызывается из `Server._run_handler`), старые слои получают `Updates`.
- `contacts.search`: фильтры `broadcasts` (только каналы) и `bots` (только боты).
- `messages.sendMessage / editMessage / saveDraft`, `editInlineBotMessage`, `channelFull`, `message`, `draftMessage`, `updateBotChatInviteRequester`, `connectedBot`: новые id; без новых полей работают как раньше (опциональные поля - через `EXTRA_FIELDS`).

**Новое в 227 - всё реализовано, заглушек нет** (`velkryn/methods/messages/layer227.py`, `rich_message.py`, `channels.py`, `account_biz.py`):
- `account.getWebBrowserSettings / updateWebBrowserSettings / toggleWebBrowserSettingsException / deleteWebBrowserSettingsExceptions`: настройки «открывать во внешнем браузере / кнопка закрытия» + исключения по доменам (таблицы `web_browser_settings`, `web_browser_exceptions`), hash -> `account.webBrowserSettingsNotModified`, изменения пушатся на другие сессии (`updateWebBrowserSettings`, `updateWebBrowserException`).
- `account.confirmBotConnection`: новое подключение бизнес-бота (`account.updateConnectedBot`) «неподтверждённое» (`connected_bots.confirmed/device/location`), другим сессиям уходит `updateNewBotConnection`; подтверждение шлёт `confirmed=true`; `connectedBot` отдаёт `date/device/location`. Бот при этом работает как и раньше.
- `channels.toggleJoinRequest(guard_bot, apply_to_invites)`: бот-страж (`chats.guard_bot_id`, `channelFull.guard_bot_id`, `user.bot_guard`); `apply_to_invites` включает «нужно одобрение» на всех действующих ссылках-приглашениях. На каждую заявку (joinChannel / importChatInvite) боту уходит `updateBotChatInviteRequester` с `query_id` (таблица `join_guard_queries`).
- `bots.setJoinChatResults`: `approved` - пользователь принят, `declined` - заявка удалена, `queued` - остаётся в очереди админов, `webView` - HTTPS-ссылка; пользователю уходит `updateJoinChatWebViewDecision`. Отвечать может только бот-страж своего запроса, повторно - `QUERY_ID_INVALID`.
- `rich_message` в `messages.sendMessage / editMessage / editInlineBotMessage / saveDraft`: `inputRichMessage` (блоки), `inputRichMessageHTML` (h1-h6, p, b/i/u/s/code/a/spoiler, ul/ol с start/type/reversed, чекбоксы, pre/code, blockquote, hr, details/summary, table, tg-emoji, math) и `inputRichMessageMarkdown` (заголовки, **жирный**, _курсив_, ~~зачёркнутый~~, ||спойлер||, `код`, ссылки, списки с вложенностью и чекбоксами, цитаты, ```код```, таблицы, $math$, `$$` блоки) разбираются в `richMessage`, хранятся в `message_rich` и приходят в `message.rich_message` клиентам 227; текст/entities сообщения - текстовое представление (для старых клиентов, поиска, уведомлений). Правка обычным текстом убирает rich-форму. Черновики хранят исходную форму (`draft_rich`) и отдают её в `draftMessage.rich_message`. Ошибки: `MESSAGE_EMPTY`, `MESSAGE_TOO_LONG`, `RICH_MESSAGE_INVALID`, `RICH_MESSAGE_TOO_LONG`, `RICH_MESSAGE_CONFLICT` (одновременно `message` и `rich_message`).
- Чекбоксы элементов списков (`pageListItem*.checkbox/checked`) кодируются для клиентов 227 (`tl/layers.py`).
- Тест: `python3 tools/run_tests.py layer227` (53 проверки), весь набор - без регрессий.

---

# Сверка с официальной layer_225.tl

Схема, которую отдаёт сервер, сверена с `layer_225.tl` (тест `tools/tests/test_schema_matches_official.py`, все определения совпадают по id и списку полей). Добавлены пропущенные флаги: `user.bot_can_manage_bots/bot_guestchat`, `channelAdminLogEventsFilter.edit_rank`, `pollResults.can_view_stats`, `messageReplyHeader.reply_to_ephemeral`, `contacts.getTopPeers.bots_guestchat`.

Обработчики приведены к схеме:
- `contacts.getTopPeers`: категория guest-chat запрашивается флагом `bots_guestchat` (раньше подмешивалась к `bots_inline`), клиентам < 225 не отдаётся.
- Журнал админа: смена тега идёт в категорию `edit_rank` (фильтр по флагу), старые записи мигрируют при старте.
- `channels.toggleSignatures`: читает `signatures_enabled` / `profiles_enabled` (раньше обращался к несуществующему `enabled`); новая колонка `signature_profiles_enabled`, поле `channel.signature_profiles`, события ToggleSignatures/ToggleSignatureProfiles пишутся только при изменении.
- Флаги бота `bot_guestchat`, `bot_can_manage_bots`; `pollResults.can_view_stats` (автор опроса); `urlAuthResultRequest.match_codes_first`.

url-auth по схеме 225 (`url_auth.py`):
- `urlAuthResultRequest.request_phone_number` ставится для домена, зарегистрированного с `register_bot_domain(bot_id, domain, request_phone=True)`; `acceptUrlAuth(share_phone_number)` кладёт `phone_number` в подписанный payload (входит в hash) только если телефон запрашивали, решение запоминается в `url_auth_grants.phone_shared` и применяется при повторных заходах; `declineUrlAuth` забывает его.
- `browser` / `platform` / `ip` / `region` (все четыре под одним флагом) берутся из сессии, которая запросила вход; при `in_app_origin` не отдаются. Базы GeoIP нет: регион только «Local network» / «Unknown».
- Колонки `bot_domains.request_phone` и `url_auth_grants.phone_shared` добавляются миграцией при старте.


---

# Дореализация 224/225 (финал)

Раньше эти поля только принимались/игнорировались. Теперь работают:

- `messages.toggleNoForwards` (+`request_msg_id`), по core.telegram.org/api/content-protection: группы/каналы — только создатель, служебное `messageActionNoForwardsToggle`, запись в журнале; личные чаты — любой может включить сразу (нужен Premium, не боты/поддержка), выключить сразу может только тот, кто включил; «выключить» от второй стороны шлёт ему `messageActionNoForwardsRequest`, ответ через `request_msg_id` (`enabled=false` — принять, `true` — отказать), в обоих случаях Toggle-ответ, запрос становится `expired`, повторный ответ -> `REQUEST_MSG_EXPIRED`; запросы протухают через `no_forwards_request_expire_period` (3 дня, отдаётся в app config); `userFull.noforwards_my_enabled/noforwards_peer_enabled`; `forwardMessages` блокируется (`CHAT_FORWARDS_RESTRICTED`), флаг `noforwards` в личных сообщениях НЕ ставится (так в доке).
- `message.from_rank`, `channelParticipantBanned.rank`, журнал `channelAdminLogEventActionParticipantEditRank` (скрыт от клиентов < 225).
- Гостевой режим не работает в группах с защитой контента; `message.guestchat_via_from`, `topPeerCategoryBotsGuestChat` (отдаётся 225-клиентам вместе с bots_inline).
- Опросы: `subscribers_only`, `countries_iso2` (проверка по стране номера), `messageActionPollDeleteAnswer`, фильтр `inputMessagesFilterPoll`, ответ на вариант опроса (`inputReplyToMessage.poll_option` -> `messageReplyHeader.poll_option`).
- Управляемые боты: `updateManagedBot` менеджеру после `createBot`; `messageActionManagedBotCreated` (сообщение пользователя менеджер-боту) создаётся в `sendBotRequestedPeer`; `requestPeerTypeCreateBot` в кнопках (+ проверка в `sendBotRequestedPeer`, для старых слоёв превращается в `requestPeerTypeUser(bot)`; разметка теперь хранится в новейшей схеме).
- `reactionsNotifySettings.poll_votes_notify_from`; `messages.reportReadMetrics` хранит метрики по (user, peer, msg, view).
- `webPageAttributeAiComposeTone` для ссылок `t.me/addtone/<slug>` (без сети).
- `messageEntityFormattedDate`: проверка даты.
- Механизм `layers.EXTRA_FIELDS` — поля новых слоёв, которых нет в классическом конструкторе.
- Тесты: `python3 tools/run_tests.py layer225_more` (69 проверок).

# Layer 225 (223 + 224 + 225 одновременно на одном порту)

> Обновление: заглушки методов 225 заменены реальной логикой (см. список «Всё реализовано» ниже).

**Схема.** Источник - полная официальная схема 225 (`layer_225.tl`, с core.telegram.org/api/layers). Дельта относительно `api.tl` + `layer224.tl` (по constructor id, а не по имени: в `api.tl` у `updates.getDifference` два id) лежит в `tools/resources/layer225.tl` (45 определений: 9 с новым id, 36 новых) -> `tools/gen_layers.py` (теперь генерирует оба оверлея, `--check` проверяет оба) -> `velkryn/tl/generated/layer225_tl.py`. Имена, уже известные раньше, регистрируются как `<имя>_L225` (декодер возвращает каноническое имя - обработчики обслуживают все слои).

**Выбор схемы под соединение** (`velkryn/tl/layers.py`): слой >= 225 -> варианты 225, при их отсутствии 224, иначе классика; 224 -> варианты 224; <= 223 и неизвестный - как раньше (байт в байт). Слои > 225 обслуживаются как 225. Объекты, существующие только в более новом слое, чем знает соединение, заменяются безопасным аналогом (`messageAction*` -> `messageActionEmpty`, `messageEntityDiff*` / `messageEntityFormattedDate` -> `messageEntityUnknown`), а апдейты отбрасываются (`Server._payload_for_layer` теперь считает это по `LAYER_NEW_NAMES` всех слоёв: `updateAiComposeTones`, `updateBotGuestChatQuery` не уходят клиентам < 225). Обязательные поля новых вариантов подставляются сами (`auth.sentCodePaymentRequired.premium_days = 0`).

**Изменилось в 225 и работает через прежние обработчики:** `messages.composeMessageWithAI` (`change_tone: string` -> `tone: InputAiComposeTone`; встроенный тон по имени, свой тон - по названию через `VELKRYN_COMPOSE_CMD`), `messages.toggleNoForwards` (+`request_msg_id`), `messages.requestUrlAuth` (+`in_app_origin`), `messages.acceptUrlAuth` (+`match_code`), `updates.getDifference`, `poll` (+`subscribers_only`, `countries_iso2`), `channelParticipantBanned` (+`rank`), `message` (+`from_rank`, `guestchat_via_from`), `inputStorePaymentAuthCode`. `channels.editCreator` / `getFutureCreatorAfterLeave` убраны из схемы 225, обработчики остаются для клиентов <= 224.

**Новые методы 225** (`velkryn/methods/messages/layer225.py`):
- **Всё реализовано, заглушек в 225 не осталось:**
  - `aicompose.createTone / updateTone / saveTone / deleteTone / getTone / getTones` (таблицы `ai_tones`, `ai_tone_saved`, хэш списка, `updateAiComposeTones` остальным сессиям владельца); `aicompose.getToneExample` - тон реально применяется к одному из трёх примеров (`num`), результат кэшируется (`ai_tone_examples`); неизвестный тон -> `TONE_INVALID`, `num` вне диапазона -> `TONE_EXAMPLE_INVALID`.
  - `bots.getAccessSettings / editAccessSettings` (таблица `bot_access`, только владелец или бот-менеджер); настройка теперь применяется к guest-упоминаниям: ограниченного бота (`restricted`) могут вызвать только владелец и `add_users`.
  - `messages.editChatCreator / getFutureChatCreatorAfterLeave`: каналы и супергруппы - через `channels.*`; **обычные группы** - передача владения с проверкой SRP-пароля (нужен облачный пароль, иначе `PASSWORD_MISSING`), прежний владелец остаётся админом, клиентам уходят `updateChatParticipantAdmin` + `updateChatParticipants`; будущий владелец - самый давний админ, иначе участник (`USERS_TOO_FEW`, если никого нет). Только для владельца (`CHAT_ADMIN_REQUIRED`).
  - `messages.declineUrlAuth` / `checkUrlAuthMatchCode` (`url_auth.py`): таблица `url_auth_pending`. Decline снимает ожидающий запрос и сохранённый допуск домена (следующий визит спросит заново). Match-коды включаются `VELKRYN_URLAUTH_MATCH=1`: первый запрос отдаёт `match_codes` (верный + 3 ложных), `acceptUrlAuth(match_code)` без верного кода -> `MATCH_CODE_INVALID`, `checkUrlAuthMatchCode` сверяет код (живёт 5 минут).
  - `messages.setBotGuestChatResult` + источник запросов: сообщение в группе/супергруппе с `@username` бота, которого в чате нет, создаёт запрос (`bot_guest_queries`) и шлёт боту `updateBotGuestChatQuery` (с цепочкой ответов в `reference_messages`); бот отвечает результатом любого вида (текст / webpage / article, фото, документ, гео, venue, контакт, игра; inline-клавиатура сохраняется) - он публикуется в чат ответом от имени бота, возвращается `InputBotInlineMessageID64` (сообщение можно править). Запрос одноразовый, живёт 10 минут (`QUERY_ID_INVALID` иначе). Отключить: `VELKRYN_GUEST_CHAT=0`. Неподдерживаемый тип результата -> `RESULT_TYPE_INVALID`; медиа проверяются как в `sendMedia` (хэши - от имени бота).
  - `messages.deleteParticipantReactions / deleteParticipantReaction`: владелец или админ с `delete_messages` убирают реакции участника (со всех сообщений чата / с одного); создателя и админов (кроме как владельцем) трогать нельзя (`CHAT_ADMIN_REQUIRED`); `updateMessageReactions` уходит всем участникам. Только группы/каналы (`PEER_ID_INVALID` для личных чатов).
  - `messages.getPersonalChannelHistory`: история личного канала профиля (`messages.channelMessages`, `limit`/`min_id`/`max_id`, `messagesNotModified` по `hash`); нет личного канала -> пустой `messages.messages`.
  - `stats.getPollStats`: график голосов во времени из `poll_votes` (почасовой для опросов моложе 3 суток, иначе по дням, не больше 60 точек); только автор опроса или админ чата; без голосов - `statsGraphError`.
  Новые конструкторы (`messageActionNoForwards*`, `messageEntityFormattedDate`, ...) принимаются/кодируются схемой, но сервер сам их ещё не создаёт.

**Тесты:** `tools/tests/test_layers_smoke.py` - 122 проверки (CRC32 всех определений 224 и 225, синхронность генераторов, кодирование 223/224/225, фолбэки, фильтр апдейтов, `aicompose.*`, `bots.*AccessSettings`, url-auth, guest-чат, реакции участников, передача владения группой (в т.ч. настоящее SRP-доказательство через RPC), медиа-результаты guest-чата, личный канал, статистика опроса). Живого прогона с настоящим клиентом 225 не было. Перегенерация: `python3 tools/gen_layers.py`.

---

# Layer 224: заглушек не осталось

- **Непрочитанные голоса**: `dialog.unread_poll_votes_count` и `forumTopic.unread_poll_votes_count` считаются по таблице `poll_unread_votes`; `pollResults.has_unread_votes`; `getUnreadPollVotes` / `readPollVotes` работают.
- **Опросы**: медиа в вариантах (`inputPollAnswer.media`), `attached_media`, `solution_media` (показывается после ответа в квизе); `poll.hash` - реальный хэш состояния опроса; при `addPollAnswer` в чат пишется служебное сообщение `messageActionPollAppendAnswer` (не в broadcast-каналах; клиентам 223 уходит `messageActionEmpty`).
- **Live-фото**: `live_photo` + `video` в `inputMediaUploadedPhoto`/`inputMediaPhoto` сохраняются и отдаются клиенту 224 в `messageMediaPhoto`; клиент 223 видит обычное фото.
- **Музыка в историях**: `stories.sendStory/editStory(music)` - документ должен быть аудио, отдаётся в `storyItem.music`. `reportMusicListen` копит прослушивания (`music_listens`). `reportReadMetrics` хранит метрики.
- **AI-текст** (`velkryn/methods/messages/textai.py`): `composeMessageWithAI` реально правит текст - proofread (пробелы, пунктуация, заглавные, "i", дубли слов, опечатки с апострофом), emojify, смена тона (formal/casual/friendly/short), перевод, и `diff_text` с `messageEntityDiffInsert/Replace/Delete`. `tone` в `translateText`/`summarizeText` применяется к результату; неизвестный тон -> `TONE_INVALID`. Своя модель: `VELKRYN_COMPOSE_CMD` (stdin -> stdout, env `VELKRYN_AI_MODE`, `VELKRYN_AI_TONE`, `VELKRYN_TO_LANG`) или `textai.COMPOSER`; дополнительные тоны для неё - `VELKRYN_AI_TONES`.
- **Mini App**: `sendBotRequestedPeer` без `msg_id` работает по `webapp_req_id` из `bots.requestWebViewButton`.

Ограничение: встроенный AI-движок - правила, а не языковая модель (стилистические тоны вроде "viking" требуют `VELKRYN_COMPOSE_CMD`). Тесты: `test_layers_smoke.py` 57 проверок, весь набор проходит.

---

# Layer 223 и Layer 224 одновременно (разные клиенты на одном порту)

**Как устроено.** Схема из `api.tl`/`api_tl.py` (то, что сервер всегда отдавал и что в проекте называется «слоем 223») **не менялась**: ею обслуживаются соединения со слоем <= 223 и с ещё неизвестным слоем. Слой 224 - надстройка: `tools/resources/layer224.tl` (только новое/изменённое, переписано из https://core.telegram.org/api/layers) -> `tools/gen_layers.py` -> `velkryn/tl/generated/layer224_tl.py`. Конструкторы 224 лежат в том же `MAP` под своими настоящими id (между слоями они не пересекаются), поэтому **разбор входящих не зависит от слоя**: пришёл id - нашли. Если имя есть в обоих слоях (`poll`, `messages.getPollResults`, `stories.sendStory`...), 224-вариант зарегистрирован как `<имя>_L224`, а `TL.decode` возвращает его под обычным именем - все обработчики обслуживают оба слоя без правок.

**Кодирование - по слою соединения.** Слой хранится в `Client.layer` (из `invokeWithLayer`), `Client.encrypt` кодирует внутри `velkryn.tl.layers.encode_layer(self.layer)`. Приложение по-прежнему строит `{"_": "poll", ...}`; для соединения со слоем >= 224 `TL.encode` подменяет имя на вариант 224 и подставляет обязательные поля, которых не было в 223 (`poll.hash=0`, `dialog.unread_poll_votes_count=0`, `forumTopic.unread_poll_votes_count=0`, `updateMessagePollVote.positions=[]`). Один и тот же апдейт у пользователя с двумя устройствами (223 и 224) уходит каждому в своей форме. Слои > 224 обслуживаются как 224 (best effort), < 223 и неизвестный - как раньше (байт в байт). Для 223-клиентов 224-только сущности не отправляются: апдейты (`updateManagedBot`) отфильтровываются в `push_to_users`, служебные действия -> `messageActionEmpty`, diff-сущности -> `messageEntityUnknown`.

**Что в 224 (официальный список):** 12 новых методов (`messages.composeMessageWithAI`, `reportReadMetrics`, `reportMusicListen`, `addPollAnswer`, `deletePollAnswer`, `getUnreadPollVotes`, `readPollVotes`, `bots.checkUsername`, `createBot`, `exportBotToken`, `requestWebViewButton`, `getRequestedWebViewButton`), 6 методов с новым id (`getPollResults` +`poll_hash`, `translateText`/`summarizeText` +`tone`, `sendBotRequestedPeer` (`msg_id` необязателен, +`webapp_req_id`), `stories.sendStory`/`editStory` +`music`), 14 новых и 19 изменённых конструкторов (poll, pollAnswer, pollResults, pollAnswerVoters, dialog, forumTopic, userFull, storyItem, messageReplyHeader, inputReplyToMessage, messageMediaPhoto/Poll и др.).

**Реализовано:** опросы с открытыми ответами (`open_answers`: любой участник добавляет вариант через `messages.addPollAnswer`, создатель или автор варианта удаляет через `deletePollAnswer`; `revoting_disabled`, `hide_results_until_close`, `shuffle_answers`, флаг `creator`; в таблицу `polls` добавлены колонки, миграция при старте); создание опроса клиентом 224 (`inputPollAnswer` без `option` - id варианта назначает сервер; `correct_answers` - позиции; клиент 223 шлёт байты как раньше); управляемые боты (`bots.createBot` - вызвавший становится владельцем, `exportBotToken` - владелец или менеджер-бот, таблица `managed_bots`); кнопки запроса чата для Mini App (в памяти 10 минут); `bots.checkUsername`.
**Заглушки / не сделано:** `composeMessageWithAI` возвращает текст без изменений (нет модели; подключается через `layer224.AI_COMPOSER`); музыка в историях, live-фото, медиа в вариантах опроса и `solution_media`, `tone` в переводе/саммари, хранение read-metrics, счётчик непрочитанных голосов - поля принимаются и игнорируются; сервисное сообщение `messageActionPollAppendAnswer` в чат не пишется. Mini App-ветка `sendBotRequestedPeer` без `msg_id` отвечает `MESSAGE_ID_INVALID`.

**Важно про «223».** В `api.tl` заголовок `// LAYER 222`; настоящий слой-223 `message#3ae56482` (`from_rank`) и ряд других конструкторов 223 в схеме по-прежнему отсутствуют (см. запись выше про теги). Работает это только потому, что клиенты ещё разбирают старые id. Для клиента 224 то же самое: всё, что в 224 не менялось, уходит в «классическом» виде. Живого прогона с настоящим клиентом 224 не было.

**Тесты:** `tools/tests/test_layers_smoke.py` (41 проверка: CRC32 всех 51 определений, синхронность генератора, байтовая идентичность для 223, 224-кодирование/декодирование, обработчики). `test_bots_smoke.py`: ожидаемый список `bots.*` теперь 35. Весь набор: 64/64.
Перегенерация: `python3 tools/gen_layers.py` (`--check` - проверка актуальности).

---

# Telethon / Pyrogram и официальные клиенты - одновременно, на одном порту

**Было.** В `req_DH_params` стоял жёсткий флаг `old = False`: сервер понимал только RSA_PAD (Android, tdesktop, iOS, tdlib). Telethon и Pyrogram RSA_PAD не реализуют - шлют `sha1(data) + data + padding` под обычным RSA, - поэтому их рукопожатие рвалось, а чтобы их подключить, приходилось переключать флаг в коде (и ломать официальные клиенты).

**Стало.** RSA-расшифровка (с blinding) выполняется один раз, затем блок разбирается автоматически: сначала как RSA_PAD (проверка sha256 - ложное срабатывание ~2^-256), если не подошёл - как старая схема (`velkryn/utils/rsa_utils.py: legacy_rsa_unwrap`). Старая схема: первый байт 0x00, затем sha1, затем TL-объект; его длина определяется разбором TL, sha1 проверяется ровно по этим байтам через `compare_digest`. Прежний `lstrip(b"\0")` убран: он съедал ведущий нулевой байт sha1 (1 рукопожатие из 256 у Telethon/Pyrogram падало бы). Дальше рукопожатие общее, ключи неотличимы. Схема пишется в debug-лог (`handshake: p_q_inner_data via legacy RSA scheme`).

**Настройка.** `VELKRYN_LEGACY_RSA=0` выключает старую схему (только официальные клиенты). Публичный ключ сервера клиентам Telethon/Pyrogram нужно подставить свой (`telethon.crypto.rsa.add_key(pem)`, у Pyrogram - список ключей в `pyrogram/session/auth.py`); отпечаток считается одинаково для обеих схем.

**Транспорты** (Pyrogram по умолчанию Abridged, Telethon - Full, оба умеют Intermediate и obfuscated) определялись и раньше; добавлено: лимит длины кадра для Abridged, проверка `length >= 12` и лимита для Full, неверный CRC32 в Full теперь закрывает соединение, а не `assert` (который пропадает под `-O`).

**Тесты.** `test_handshake_smoke.py`: рукопожатие по старой схеме, 5 одновременных (3 legacy + 2 RSA_PAD), sha1 с нулевым первым байтом, мусор / шифртекст >= модуля / нули отклоняются, `VELKRYN_LEGACY_RSA=0`, шифрованный пинг на ключе, полученном по старой схеме. Не проверено с настоящими Telethon/Pyrogram (в окружении нет сети и пакетов) - клиентская сторона в тесте написана по их исходникам/спецификации.

---

# Веб-портал (аналог my.telegram.org)

`velkryn/web/` (portal.py + templates/ + static/), чистый Python (stdlib) + HTML/CSS/JS, чёрно-зелёная тема (#1DF13B). Запускается внутри основного сервера (`__main__` -> `web_portal.install`), поэтому код подтверждения приходит прямо в чат аккаунта (от системного аккаунта 777000), а также пишется в лог сервера. Пункты меню: **API development tools** (создание/правка приложения, api_id, api_hash, адрес сервера и публичный ключ), **Delete account**, **Log out** (последний).

Страницы: `/auth`, `/apps`, `/delete`; действия: `/auth/send_password`, `/auth/login`, `/auth/logout`, `/apps/create`, `/apps/save`, `/delete/send_code`, `/delete/confirm`. Приложения хранятся в реестре `api_apps` (его проверяет `auth.*`, см. раздел про api_id/api_hash), по умолчанию одно приложение на аккаунт.

Настройки (окружение): `VELKRYN_PORTAL_PORT` (8081, 0 = выключить), `VELKRYN_PORTAL_HOST` (0.0.0.0), `VELKRYN_BRAND` (Velkryn - название на сайте), `VELKRYN_PORTAL_MAX_APPS` (1), `VELKRYN_PORTAL_SECURE=1` (Secure-cookie, когда сайт за HTTPS), `VELKRYN_PORTAL_TRUST_PROXY=1` (IP клиента из X-Forwarded-For - только за своим reverse proxy). Сам портал отдаёт обычный HTTP: для продакшена поставьте перед ним nginx/caddy с TLS. Автономный запуск для разработки: `python3 -m velkryn.web.portal` (коды тогда только в логе).

Безопасность: код 6 цифр, живёт 5 минут, 5 попыток, привязан к номеру/аккаунту; одинаковый ответ для неизвестного номера (нет перебора аккаунтов); лимиты на отправку кодов (на номер и на IP); сессии в БД по хэшу токена, cookie HttpOnly + SameSite=Lax; CSRF (double-submit токен + проверка Origin); CSP без inline-скриптов, X-Frame-Options, nosniff; весь пользовательский ввод экранируется. Удаление аккаунта требует свежий 11-символьный код из приложения (регистр важен, формат как `wEbpFWCNSMY`; 5 попыток, 5 минут) и теперь доступно и аккаунтам с 2FA. Удаление выносит логику в `account_ext.purge_account` (её же использует `account.deleteAccount`) и удаляет API-приложения владельца.

**2FA на портале.** Вход всегда начинается с кода из приложения (отправляется для любого номера, ответ `send_password` одинаков - 2FA не раскрывается). Если у аккаунта есть облачный пароль, после верного кода показывается второй шаг: облачный пароль (`/auth/check_password`, подсказка пароля показывается только на этом шаге); сессия открывается только после обоих факторов, одним паролем без кода войти нельзя (запись пароля выдаётся только после верного кода). Переменная `VELKRYN_PORTAL_2FA_WITH_CODE` удалена - режим «код + пароль» теперь единственный. Пароль проверяется на сервере: из присланного пароля считается `x` по KDF из https://core.telegram.org/api/srp (SHA256/PBKDF2-SHA512, 100000 итераций, в потоке) и сравнивается `g^x mod p` с сохранённым verifier (`utils/srp.py: check_password`); пароль нигде не хранится и не логируется. Браузерный SRP не используется, т.к. WebCrypto недоступен на обычном HTTP - ставьте портал за HTTPS. Лимиты на подбор: 5 попыток на запись, 10 за 15 минут на аккаунт, 40 в час на IP.

**Аудит безопасности портала.** Исправлено: (1) подбор 6-значного кода - раньше можно было обходить лимит записи, запрашивая новые коды (до ~25 попыток за 10 минут на номер); теперь новый запрос кода аннулирует старые, а на номер действует общий лимит 12 попыток ввода в час независимо от записи и IP; (2) HTTP-разбор: дубли `Content-Length`/`Host`/`Origin`/`Cookie` и более 100 заголовков отклоняются. Проверено и в порядке: экранирование вывода и CSP, CSRF (токен + Origin), хэширование токенов сессий, привязка кодов к номеру/аккаунту, одноразовость, whitelist статики, лимиты на пароль, отсутствие входа по одному паролю. Остаточные риски: по времени ответа `send_password` можно отличить существующий номер (отправка в чат занимает время); cookie получают `Secure` только при `VELKRYN_PORTAL_SECURE=1` (включайте за HTTPS); с `VELKRYN_PORTAL_TRUST_PROXY=1` без своего прокси IP-лимиты обходятся подделкой `X-Forwarded-For`.

**Вёрстка панели.** Публичный ключ на странице `/apps` переносится по ширине блока (раньше уезжал за край и требовал горизонтальной прокрутки); поле облачного пароля оформлено как остальные поля ввода (`input[type=password]` не был стилизован).

Тест: `tools/tests/test_portal_smoke.py` (72 проверки по настоящему сокету).

---

# API-приложения (api_id / api_hash)

Раньше `api_id` только записывался в сессию (`initConnection`), `api_hash` не проверялся вообще. Теперь есть реестр приложений: `velkryn/methods/db/api_apps_db.py` (таблицы `api_apps`, `api_settings`) и проверка пары в `auth.sendCode`, `auth.exportLoginToken`, `auth.importBotAuthorization`, `auth.importWebTokenAuthorization`, `auth.initPasskeyLogin`: неизвестный id или неверный hash -> `API_ID_INVALID`, забаненное приложение -> `API_ID_PUBLISHED_FLOOD`.

Режимы (`python3 tools/api_admin.py mode off|warn|strict`, переменная `VELKRYN_API_CHECK` приоритетнее): `off` - не проверять, **`warn` (по умолчанию)** - принимать, но писать предупреждение в лог, `strict` - отклонять. Доверенные id (официальные клиенты 2040, 2496, 6, 4, 8, 2834, 21724, 1025907 и всё, что добавлено `trust`) проходят без проверки hash, т.к. их hash зашит в сборки.

`tools/api_admin.py`: `create`, `list`, `show`, `edit`, `reset-hash`, `ban`/`unban`, `delete`, `trust`/`untrust`, `mode`, `usage` (какие api_id реально видны в сессиях и зарегистрированы ли они). Перезапуск сервера не нужен. Тест: `tools/tests/test_api_apps_smoke.py` (30 проверок). Всего 60/60 тестов.

---

# payments.upgradeStarGift: отправитель может апгрейдить подарок, который подарил

Раньше `upgradeStarGift` / `inputInvoiceStarGiftUpgrade` принимали только владельца подарка, поэтому отправитель, жмущий "Улучшить" на подарке другому человеку, получал `SAVED_ID_INVALID`. Теперь, если подарок ещё не улучшен и `from_id` - ты, апгрейд проходит: платит отправитель (0, если апгрейд предоплачен), уникальный подарок остаётся у получателя, сервисное сообщение уходит в чат с получателем. Третьим лицам по-прежнему `SAVED_ID_INVALID`. При отказе в debug-лог пишется причина (подарок не найден по msg_id / принадлежит другому пользователю). Тест: `test_gifts_smoke.py`.

---

# Тесты: заглушки зависимостей и починка

- `tools/stubs/` - заглушки `loguru`, `icecream`, `uvloop`, `tgcrypto` (AES-IGE/CTR реально реализованы через `cryptography`), чтобы тесты шли без установки пакетов. Запуск: `python3 tools/run_tests.py [часть имени]`. На боевом сервере этот каталог в `PYTHONPATH` добавлять НЕ нужно.
- Падали 7 тестов (и до последних правок тоже) - устарели сами тесты, код сервера не менялся: после появления Premium-гейта (Business, quick replies, transcribeAudio, теги/названия сохранённых реакций, emoji-статус, stealth-режим историй) тестовым пользователям не выдавался Premium; `viewSponsoredMessage`/`clickSponsoredMessage` теперь требуют выданный сервером `random_id` (реклама только в broadcast-каналах); `sendStarGiftOffer`/`resolveStarGiftOffer` реально работают, а тест ждал старые коды-заглушки; в `stories` тест обращался к TL-объекту как к dict.
- Новый `test_cdn_calllogs_graph_smoke.py` (40 проверок): CDN выключен/включён, редирект, AES-CTR-поток, хэши, reupload после вытеснения, истёкший токен; `loadAsyncGraph` (zoom, чужой/просроченный токен); `saveCallDebug`/`saveCallLog`.
- Итог: 58/58 тестов проходят.

---

# CDN реализован полностью, но по умолчанию выключен

Модуль `velkryn/methods/upload/cdn.py`: `upload.fileCdnRedirect` из `upload.getFile` (только если клиент прислал `cdn_supported` и файл публичного типа: документ/фото/аватар/превью набора), `upload.getCdnFile` (AES-256-CTR, счётчик = iv с последними 4 байтами `offset/16`), `upload.getCdnFileHashes`, `upload.reuploadCdnFile` (после вытеснения из кэша -> `cdnFileReuploadNeeded` -> повторная загрузка), `help.getCdnConfig` и dcOption с флагом `cdn` в `help.getConfig`.

**Выключен**: без настройки `getCdnConfig` отдаёт пустой список ключей, в `getConfig` нет CDN-DC, `getFile` никогда не редиректит - клиент видит сервер без CDN.

**Включение** - переменные окружения (или те же ключи строчными в `data/cdn.json`, например `{"enabled": true, "dc_id": 201, "host": "1.2.3.4"}`):
`VELKRYN_CDN=1`, `VELKRYN_CDN_DC_ID` (201), `VELKRYN_CDN_HOST` (по умолчанию `VELKRYN_PUBLIC_IP`), `VELKRYN_CDN_PORT` (по умолчанию порт сервера - CDN-соединения обслуживает этот же процесс), `VELKRYN_CDN_PUBKEY` (PEM, по умолчанию `data/secrets/pubkey.asc`), `VELKRYN_CDN_MIN_SIZE` (0), `VELKRYN_CDN_CACHE_MB` (512), `VELKRYN_CDN_TTL` (86400). Перезапустить сервер; правок кода не нужно. Для отдельного CDN-хоста достаточно поднять второй экземпляр и указать его `HOST`/`PORT`.
Не проверено запуском (в окружении нет `tgcrypto`/`loguru`), только `py_compile`.

---

# `stats.loadAsyncGraph`, `phone.saveCallDebug`, `phone.saveCallLog` реализованы

- `stats.loadAsyncGraph`: токены графиков хранятся в таблице `stats_async_graphs` (срок 24 ч, привязаны к пользователю). Хелпер `stats_boosts.async_graph_put(user_id, series, xs, kind, zoom=None)` возвращает `statsGraphAsync`; `loadAsyncGraph` отдаёт `statsGraph` (с `x` - zoom-вариант, если он был сохранён), для чужого/просроченного токена - `statsGraphError`. Пока ни один существующий график не переведён на async - подключать через хелпер.
- `phone.saveCallDebug`: проверяет `DataJSON` (валидный JSON, до 256 КБ) и сохраняет в `call_debug`.
- `phone.saveCallLog`: собирает загруженный `inputFile` из `file_parts` (до 8 МБ), сохраняет в `call_logs`, удаляет части; `FILE_PARTS_INVALID` / `FILE_TOO_BIG` при ошибках.
- Не проверено запуском: в окружении нет зависимостей (loguru), только `py_compile`.

---

# `WALLPAPER_INVALID` после переимпорта тем

Клиент запрашивает обои по slug / id, которые запомнил от прошлого импорта (Android хранит их для карточек тем), а переимпорт удалял старые строки -> `WALLPAPER_INVALID`. Теперь при переимпорте старые slug и id записываются как алиасы (`wallpaper_aliases`) и ведут на новые обои: `account.getWallPaper` / `installWallPaper` / `saveWallPaper` их находят. Если slug всё же неизвестен, сервер пишет в лог `[wallpaper] inputWallPaperSlug '...' unknown` - по этой строке видно, что именно просит клиент. Тест в `test_import_assets_smoke` (25).

---

# Темы не отображались: список тем на клиенте указывал на удалённые документы (хэш не менялся при переимпорте)

**Что сравнивали.** Ответ `account.getChatThemes` / `account.getThemes` по полям (theme, themeSettings, wallPaper, wallPaperSettings, document, photoSize), выдачу `upload.getFile` (файл и превью `m`) и импорт - с оригинальным ответом настоящего Telegram (`data/chat_themes/*.json`) и с upstream velkryn (`Theme.to_tl`, `ThemeSettings.to_tl`, `Wallpaper.to_tl`, `_create_chat_themes`). Структура TL совпадает с настоящим Telegram, файлы отдаются целиком и превью тоже. Расхождение нашлось в другом месте - в идентификаторах и хэше.

**Причина.**
1. Каждый импорт тем создавал обои и документы с НОВЫМИ случайными id, а старые строки и файлы удалял (`_drop_old_rows`). Клиент, получивший список раньше, держал в кэше id уже удалённых документов: `upload.getFile` -> `LOCATION_INVALID`, карточки тем не рисовались. Так происходило после каждого из предыдущих «фиксов» (каждый фикс = переимпорт).
2. Хэш списка (`getChatThemes`, `getThemes`) считался только по эмодзи и ДЛИНЕ JSON настроек, id обоев и документов в него не входили. Новые случайные id той же длины давали тот же хэш -> сервер отвечал `themesNotModified`, и клиент не получал новый список, сколько бы раз ни перезапускали сервер.

**Что сделано**
- Id документов, обоев, их `access_hash` и `slug` теперь считаются от содержимого файла и превью (`chat_theme_import._det_id`). Переимпорт даёт те же id, старые кэши клиентов остаются рабочими. `db.add_media_file(fixed_id=, fixed_access_hash=)` и `chat_settings_db.create_wallpaper(fixed=)` для этого.
- Хэш `getChatThemes` / `getThemes` (`chat_settings.catalogue_hash`) считается по всему содержимому: цвета, id и slug обоев, id/размер/превью документов. Есть `THEMES_HASH_REV`: увеличьте, чтобы все клиенты один раз перезапросили списки. Хэш изменился относительно прежнего, поэтому клиенты перезапросят списки сами.
- База, импортированная старым кодом (случайные slug), переимпортируется один раз при старте автоматически.
- Диагностика: при старте в логе `[themes] catalogue: ... N problem(s)`; `account.getChatThemes` пишет `[themes]` WARNING, если у обоев нет документа/превью/данных; `upload.getFile` пишет `[files] getFile: document <id> ... not found`, если клиент просит документ, которого нет (признак устаревшего кэша клиента).
- Тесты: `test_import_assets_smoke` (24) - после переимпорта хэш и id документов не меняются.

**Что сделать.** Положить файлы поверх проекта, перезапустить сервер (в логе должна быть строка `[themes] catalogue: 8 themes ... 0 problem(s)`). На клиенте один раз полностью закрыть и открыть приложение; если темы не появились - переустановить (Android хранит файлы паттернов тем отдельно от кэша «Использование памяти»). Если и после этого пусто, пришлите строки `[themes]` и `[files]` из лога сервера и версию клиента.

---

# `account.getThemes`: у default-тем теперь есть emoji

Лог показал, что экран «Цветовая тема» на Android берёт карточки из `account.getThemes(format=android)`, а не из `getChatThemes`. `default`-темы там уходили с `emoticon=None`, а карточка рисуется как «тема с эмодзи» (🏠, 🎨, 🐥...). Теперь `emoticon` заполнен, хэш списка изменён (клиент перезапросит). В лог добавлены строки `[themes] account.getChatThemes / getThemes`.

---

# Чат-темы не показывались на Android: из 8 тем были видны только локальные «дом» и «палитра»

**Причина.** Обои тем (`application/x-tgwallpattern`, файлы `N_0.tgv` / `N_1.tgv`) импортировались как «голый» документ: без превью (`document.thumbs`), без `documentAttributeImageSize` и с `dark=0` у ночного варианта. Настоящий Telegram отдаёт у каждого такого документа JPEG-превью типа `m` (~155x320). Android строит карточки чат-тем именно по превью обоев; на документе без `thumbs` обработка списка обрывается, и клиент оставляет только свои две карточки. Ошибок в логе сервера при этом нет.

**Что сделано**
- Новый модуль `velkryn/methods/account/chat_theme_import.py` (импорт тем переехал из `tools/import_downloaded_assets.py`, инструмент теперь просто вызывает его). Документ обоев теперь сохраняется с превью (`<N>_<k>.thumb.jpg` рядом с `.tgv`; нет файла - рисуется градиент из цветов обоев, нужен Pillow), с размером изображения из JSON и флагом `dark` у ночного варианта.
- День и ночь делят один файл: хранится один раз (раньше два одинаковых). Повторный импорт удаляет старые строки обоев и файлы темы, а не копит их.
- Сервер сам импортирует `data/chat_themes` при старте, если тем нет или у импортированных обоев нет превью (то есть БД, наполненная старым импортёром, чинится сама, руками ничего запускать не нужно). Отключить: `VELKRYN_NO_THEME_AUTOIMPORT=1` (так сделано в smoke-тестах).
- `tools/make_theme_thumbs.py` - рисует превью по `.tgv` (rsvg-convert + Pillow). В архив уже положены готовые `*.thumb.jpg` для 8 тем.
- `chat_settings_db.create_wallpaper(..., dark=False)`.
- Тесты `test_import_assets_smoke.py` (22): превью, ImageSize, dark, общий файл, отдача превью и файла через `upload.getFile`, отсутствие дублей при повторном импорте.

**Что сделать.** Положить архив поверх проекта (в нём уже есть `data/chat_themes`), перезапустить сервер: темы импортируются сами. На клиенте очистить кэш (Настройки -> Данные и память -> Использование памяти) или переустановить приложение: Android хранит прошлый список тем (хэш) и мог закэшировать пустой.

---

# `THEME_INVALID` на `account.saveTheme(inputTheme(id=8000))`

`default`-темы из `account.getThemes` (id 8000+N, slug `default_N`) не лежат в таблице тем, и `saveTheme` / `installTheme` / `getTheme` их не находили. Теперь `saveTheme` и `installTheme` для них возвращают `OK` (ничего не сохраняют), `getTheme` отдаёт саму тему. Тесты: `test_chat_settings_smoke` (81).

---

# `INPUT_CONSTRUCTOR_INVALID_7AE43737` и `WALLPAPER_INVALID` при смене темы на Android

- `7AE43737` - это `account.installTheme` старого слоя (`flags`, `dark`, `format`, `theme`), которого не было в схеме. Android шлёт его, например, с `flags=0`, чтобы снять установленную тему. Добавлен как `account.installTheme_legacy` (`tl/generated/__init__.py`), обработчик делегирует обычному `installTheme`.
- `account.installWallPaper` со слагом `fqv01SQemVIBAAAApND8LDRUhRU` (встроенные обои-«каракули» Android, сервер их не отдаёт) раньше падал с `WALLPAPER_INVALID` и ломал переключение темы. Теперь это no-op с `OK`.
- Тесты в `test_chat_settings_smoke.py` (78).

---

# Темы и обои грузились медленно и не все

- `db.get_media_data`: небольшой LRU-кэш (96 МБ, файлы до 24 МБ). Раньше каждый кусок `upload.getFile` заново читал весь файл из sqlite, а Android качает обои всех чат-тем одновременно.
- `resolve_message_file_bytes`: на запрос превью (`thumb_size`) без отдельного превью теперь отдаётся сам файл для любых `image/*`, `x-tgwallpattern`, `x-tgsticker`. Раньше для jpeg/svg-обоев был `not found`, и карточка темы ждала файл бесконечно.

---

# Настройки чатов -> «Цветовая тема»: карточки были пустыми

**Причина.** Строка «Цветовая тема» в Android строится не из `account.getChatThemes` (это выбор темы внутри чата), а из `account.getThemes(format=android)`: клиент берёт оттуда `default`-темы с `settings` и делает из них карточки акцентов. Сервер отдавал только личные облачные темы пользователя, то есть пустой список.

**Что сделано.** `account.getThemes` теперь отдаёт по одной `default`-теме (id 8000+N, slug `default_N`) на каждую тему каталога (импортированные из `chat_themes` или 12 встроенных) с их day/night `settings`, плюс личные темы. Хэш учитывает каталог, так что после повторного импорта клиент перезапросит список. Обновлены тесты `test_chat_settings_smoke.py`.

**Что сделать.** Перезапустить сервер; на клиенте после входа список перезапросится сам (хэш изменился).

---

# Импортированные стикеры и темы не доходили до клиента

**Причина.** Для встроенных наборов (`inputStickerSetAnimatedEmoji`, `...Dice`, `...EmojiAnimations`, `...EmojiGenericAnimations`, статусы, иконки тем) `resolve_set` всегда отдавал пустой «виртуальный» набор и в БД не заглядывал. `import_downloaded_assets.py` набор в БД клал, но связи «конструктор -> набор» не было. Android рисует эмодзи на карточках тем (Настройки -> Настройки чатов -> Цветовая тема) из набора `AnimatedEmojies`, получал пустой и оставлял заглушки.

**Что сделано**
- Новая таблица `system_sticker_sets (key, set_id)`; `sticker_db.set_system_set / get_system_set`.
- `import_stickersets` записывает связь и для только что импортированных наборов, и для уже импортированных (заново скачивать ничего не нужно).
- `resolve_set` сначала смотрит импортированный набор, и только потом отдаёт пустой. Для кубиков эмодзи нормализуется без `FE0F`.
- Тест в `test_import_assets_smoke.py` (15 проверок).

**Что сделать.** Перезапустить сервер и один раз выполнить `python3 tools/import_downloaded_assets.py --only stickersets`. В приложении после этого лучше очистить кэш (Настройки -> Данные и память -> Использование памяти) или переустановить клиент: Android мог закэшировать пустой набор.

---

# Вход на Android зависал: соль сервера привязана к ключу (`server.py`)

**Причина.** Соль сервера (`server_salt`) считалась от `auth_key_id`, то есть у каждого ключа была своя. Официальные клиенты ведут один список солей на весь DC и пользуются им на всех соединениях. У Android это постоянный ключ, временный PFS-ключ (`bindTempAuthKey`) и медиа-ключ, у tdlib - общая соль DC. Соль, выученная на одном соединении, на другом ключе отвергалась `bad_server_salt`, клиент менял соль обратно, и так по кругу. Экран входа висел, а в логе были `bad_server_salt(... error_code=48 ...)`. Раньше (соль = 0, без проверки) этого не было.

**Что сделано**
- Соль теперь одна на сервер: `HMAC(секрет, окно 1 ч)`, как на настоящих DC. `salt_for` / `valid_salts` / `future_salts` по-прежнему принимают `auth_key_id`, но игнорируют его.
- Принимается соль из рукопожатия (`new_nonce[:8] xor server_nonce[:8]`, 30 минут): первый запрос клиента больше не стоит лишнего круга `bad_server_salt`.
- Допуск по часам: соли окон `now ± 2` (`VELKRYN_SALT_TOLERANCE`, по умолчанию 2). Телефон или эмулятор с часами на час-два вперёд или назад больше не ломает вход.
- Предохранитель: после 3 неверных солей подряд на одном соединении кадр пропускается (с предупреждением в логе), следующая верная соль сбрасывает счётчик. Соль - подсказка против повторов, а не повод запереть клиента навсегда.
- В лог добавлено предупреждение `bad server salt from auth_key_id=... (got ..., expected ...)`: видно, что именно прислал клиент.
- Отключить проверку целиком по-прежнему можно: `VELKRYN_ENFORCE_SALT=0`.

**Тесты.** `test_handshake_smoke.py` (23): общая соль, соль из рукопожатия, допуск окон, предохранитель. Новый `test_android_login_smoke.py` (10) проигрывает вход Android байт в байт: рукопожатие, первый запрос со старой солью, `bad_server_salt`, повтор, `get_future_salts`, `auth.sendCode` в контейнере, соль между разными ключами. В `test_auth_smoke.py` убрана устаревшая проверка «wrong session -> ENCRYPTED_MESSAGE_INVALID»: в `bindTempAuthKey` `temp_session_id` намеренно «мягкая» проверка (только лог), потому что официальные клиенты заполняют её по-разному.

---

# Платный директ канала: цена в `channelFull` компаньона

Клиент брал цену директа канала из `channel` / `channelFull` компаньона (monoforum), а в `channelFull` её не было (`send_paid_messages_stars` читался со строки компаньона, где 0, цена лежит у родительского канала). Клиент считал директ бесплатным, слал без `allow_paid_stars` и получал `ALLOW_PAYMENT_REQUIRED_<N>` (тост «Price went up from 0 to N»). Теперь `channelFull` и `channel` компаньона несут цену для зрителя (`monoforum.paid_price_for`; админам и исключениям - нет), `paid_messages_available` считается так же. Тест: `test_paid_messages_smoke.py` (44).

---

# Реструктуризация `velkryn/velkryn`: модули переехали в `methods/<группа>/`

Логика не менялась, только расположение и импорты (в коде, тестах и `tools/`). Результаты всех `tools/tests` до и после идентичны.

| Было (`velkryn/`) | Стало (`velkryn/methods/`) |
|---|---|
| `auth_db`, `channels_db`, `chat_settings_db`, `contacts_db`, `effects_db`, `profile_db`, `sponsored_db`, `sticker_db`, `upload_db` | `db/` (слой БД всех групп методов) |
| `sfu`, `simulcast`, `sctp`, `rtcp`, `bwe`, `svc`, `turn`, `rtmp` | `phone/` (звонки, SFU, медиа) |
| `send_as`, `send_limits`, `paid_messages`, `link_preview` | `messages/` |
| `countries`, `gift_looks`, `store_verifiers` | `payments/` |
| `system_accounts` | `bots/` |
| `premium`, `premium_gate` | `premium/` (новая группа) |

Остались в корне пакета: `db.py`, `server.py`, `connection.py`, `__main__.py`, `enums.py`, `exceptions.py`, `proxy.py`, `buffered_stream.py`, `tl/`, `types/`, `utils/`, `assets/`.
Примеры: `import velkryn.methods.db.contacts_db as kdb`, `from velkryn.methods.premium import premium as premium_mod`, `from velkryn.methods.phone import sfu`.
`system_accounts.AVATAR_PATH` теперь считается от `parents[2]` (папка `assets/` не двигалась).

---

# Крафт подарков, платные сообщения, импорт чат-тем (`gifts.py`, `paid_messages.py`, `import_downloaded_assets.py`)

## new_session_created (2026-11-15)
- Как в оригинальном velkryn: на первое сообщение session_id, которого сервер ещё не видел для этого auth key, клиенту шлётся `new_session_created` (first_msg_id, unique_id, server_salt). Клиент по нему переотправляет запросы, потерянные при переподключении, и синхронизирует апдейты — это лечит «часики» без перезахода в чат. Отключается `VELKRYN_NEW_SESSION=0`.
- Диагностика: `VELKRYN_TRACE=1` — подробный лог; медленные RPC (>300 мс) пишутся как WARNING "RPC ... took N ms".
- translateText: ошибка TRANSLATION_UNAVAILABLE теперь 400 (клиент не повторяет бесконечно при 500).

## `payments.craftStarGift`: STARGIFT_CRAFT_INVALID
- Лимит был 2-4 подарка, по официальной доке - **1-4** (`CRAFT_MIN = 1`): клиент даёт сжечь один подарок, сервер отвечал `STARGIFT_CRAFT_INVALID`.
- Подарки, выданные готовыми (`grant_saved_gift`, коллекции нет в `star_gifts`), тоже падали с `STARGIFT_CRAFT_INVALID`. Теперь коллекция берётся у ПЕРВОГО подарка (как в API), а если её нет в `star_gifts` - из самого подарка; номер/slug подбираются без коллизий, результат копирует атрибуты «сырого» подарка.
- Пустой список и больше 4 подарков по-прежнему `STARGIFT_CRAFT_INVALID`. Тесты: `test_craft_smoke.py` (39).

## Платные сообщения (п. 4 TODO)
- Цена видна клиенту только в `users.getUsers/getFullUser`; в остальных `user` (диалоги, апдейты, поиск, отправители сообщений) поля не было, и клиент сбрасывал цену в «бесплатно» и слал без `allow_paid_stars`. Теперь `to_tl_user(viewer_id=...)` сам ставит `send_paid_messages_stars` (цена именно для этого зрителя, нет - если он освобождён), `users_wrap` тоже отдаёт цену зрителя, а не «голую».
- После оплаты отправителю и получателю уходит `updateStarsBalance` (раньше баланс в клиенте не менялся до перезахода на экран Stars).

## `import_downloaded_assets.py --only chat_themes` (п. 6 TODO)
- Импорт тем чатов из `data/chat_themes` (то, что скачал `tools/download/chat_themes.py`): эмодзи, название, day/night-настройки, цвета, файлы обоев (в `wallpapers` + `media_files`). Таблица `imported_chat_themes`.
- Если хоть одна тема импортирована, `account.getChatThemes` отдаёт их вместо 12 встроенных, `messages.setChatTheme` проверяет эмодзи по тому же каталогу, hash учитывает содержимое. Без импорта поведение прежнее.
- Теперь скрипт импортирует всё, что качают `tools/download/*`: reactions, stickersets, gifts, chat_themes, emoji_groups. Тест: `test_import_assets_smoke.py` (11).

---

# Платные сообщения пользователям, платные сообщения в звонках (`paid_messages.py`, `phone/groupcalls.py`)
- Premium-пользователь задаёт цену в `account.setGlobalPrivacySettings(noncontact_peers_paid_stars)` (1..`VELKRYN_PAID_MSG_MAX_STARS`=10000, без Premium - `PREMIUM_ACCOUNT_REQUIRED`; `VELKRYN_PAID_MSG_REQUIRE_PREMIUM=0` снимает проверку). Цена видна в `getGlobalPrivacySettings`, `user.send_paid_messages_stars` и `userFull.send_paid_messages_stars` (для конкретного зрителя, 0/нет - если он освобождён).
- `sendMessage/sendMedia/sendMultiMedia/forwardMessages` пользователю с ценой: `allow_paid_stars` меньше цены x число сообщений -> `403 ALLOW_PAYMENT_REQUIRED_<N>`, нет Stars -> `BALANCE_TOO_LOW`; списывается только реальная цена. Получатель получает сумму минус комиссия (`VELKRYN_PAID_MSG_COMMISSION_PERMILLE`=850). Бесплатно: контакты получателя, те, кому получатель писал первым, исключения `toggleNoPaidMessagesException`, боты. Автодобавление в контакты при первом сообщении платящего отменяется.
- `account.getPaidMessagesRevenue` - сумма невозвращённых Stars, потраченных пользователем на сообщения мне (`parent_peer` - для директа канала). `toggleNoPaidMessagesException(refund_charged)` возвращает всё отправителю (получатель отдаёт то, что получил).
- Групповые звонки: `sendGroupCallMessage(allow_paid_stars)` списывает Stars (канал `-id` или владелец чата), `getGroupCallStars` считает сумму и топ-доноров (`VELKRYN_GROUPCALL_MAX_PAID_STARS`).
- `message.paid_message_stars` хранится (таблица `paid_msg_stars`) и отдаётся в сообщении обеим сторонам.
- Служебные сообщения: `messageActionPaidMessagesRefunded` (в личном чате при `refund_charged`, `count` и `stars`) и `messageActionPaidMessagesPrice` (в канале при смене цены или переключении директа, `channels.updatePaidMessagesPrice`; без изменений не создаётся).
- Платный директ канала (monoforum): подписчик платит `paid_messages_stars` канала за каждое сообщение (`ALLOW_PAYMENT_REQUIRED_<N>`, `BALANCE_TOO_LOW`); админы и создатель бесплатно; Stars идут на счёт канала (`-channel_id`) минус комиссия. `toggleNoPaidMessagesException(parent_peer)` добавляет и убирает исключения (флаг `monoForumDialog.nopaid_messages_exception`, `updateMonoForumNoPaidException` другим админам), `refund_charged` возвращает Stars, `getPaidMessagesRevenue(parent_peer)` считает по каналу.
- Тесты: `test_paid_messages_smoke.py` (41), `test_groupcalls_smoke.py` (109).

---

# Розыгрыши, платное медиа, чеки Google Play / App Store (`payments/giveaways.py`, `paid_media.py`, `store_receipts.py`)

## Чеки магазинов приложений (`store_receipts.py`)
- `assignPlayMarketTransaction` (JSON покупки Play) и `assignAppStoreTransaction` (чек приложения: PKCS#7/BER с in-app записями, его base64, транзакция StoreKit 2 в виде JWS или JSON) разбираются по-настоящему: продукт, id транзакции (`orderId`/`purchaseToken`, `transaction_id`), `purchaseState` (отменённые и ожидающие отклоняются), пакет/bundle id, дата покупки (не из будущего, не старше `VELKRYN_STORE_MAX_AGE_DAYS`=7). В чеке App Store лежат все покупки устройства: берётся неиспользованная запись, подходящая под назначение платежа.
- **Google Pay / Apple Pay в `sendPaymentForm` - это чеки Play / App Store, а не банковские токены**: `payment_token` / `payment_data` разбираются тем же кодом. Банковские карты по-прежнему `PAYMENT_PROVIDER_INVALID`.
- Защита от повтора: таблица `store_transactions`. Тот же чек от того же аккаунта - успех без повторной выдачи (клиенты досылают незавершённые покупки), от другого - `RECEIPT_ALREADY_USED`. Ошибки: `RECEIPT_EMPTY/INVALID/CANCELLED/PENDING/EXPIRED/UNVERIFIED`, `PURPOSE_INVALID`.
- Режимы `VELKRYN_STORE_VERIFY`: `basic` (по умолчанию: разбор и проверки выше), `strict` (плюс проверка вашей функцией `store_receipts.set_verifier(fn)` - вызов Google purchases API / App Store Server API; без неё все чеки отклоняются), `trust` (как раньше: любой непустой чек, непонятный получает id по хэшу). Подписи PKCS#7 и токены Play без Apple/Google проверить нельзя - для настоящих денег нужен `strict`.
- Назначения: Stars (пополнение, подарок), Premium (подписка, подарок), **Premium gift codes** (`inputStorePaymentPremiumGiftCode`: коды получателям, сообщение `messageActionGiftCode`, бусты каналу при `boost_peer`), **розыгрыши Premium и Stars**. `inputStorePaymentAuthCode` отклоняется.
- Опции `getStarsTopupOptions/getStarsGiftOptions/getStarsGiveawayOptions/getPremiumGiftCodeOptions` отдают `store_product` (`stars_topup_<N>`, `stars_gift_<N>`, `stars_giveaway_<N>`, `premium_gc_<мес>m_<users>u`); чек на известный продукт обязан совпасть с назначением. `VELKRYN_STORE_PRODUCTS=0` убирает `store_product`.
- В истории Stars покупки показываются как Google Play / App Store (`starsTransactionPeerPlayMarket/AppStore`). Для оператора: `list_transactions`, `refund_transaction(store, txn)` (возврат Stars, отзыв Premium, отмена идущего розыгрыша).

## Розыгрыши (`giveaways.py`)
- Запуск: чек Play/App Store, `sendStarsForm` по `inputInvoicePremiumGiftCode/inputInvoiceStars` (оплата Stars: Premium - `gifts.PREMIUM_STARS` за победителя, Stars-розыгрыш - призовой фонд) или `launchPrepaidGiveaway`. В канал уходят `messageMediaGiveaway` и `messageActionGiveawayLaunch`. Проверки: канал-вещание и права админа, до 10 доп. каналов, до 10 стран, срок (`VELKRYN_GIVEAWAY_MIN_SECONDS`=10 ... `MAX_DAYS`=31), тарифы Stars. Повтор `random_id` не создаёт второй розыгрыш.
- Участники в момент окончания: подписчики всех каналов, не админы, страна по телефону (`countries_iso2`), при `only_new_subscribers` - вступившие после запуска. `getGiveawayInfo` отвечает до и после (`participating`, `joined_too_early_date`, `admin_disallowed_chat_id`, `disallowed_country`, `preparing_results`, результаты с `gift_code_slug` / `stars_prize` / `activated_count`).
- В `until_date` фоновая задача (`VELKRYN_GIVEAWAY_SWEEP`, 5 с) случайно выбирает победителей: Premium - gift code (сообщение `messageActionGiftCode` от «Telegram», `via_giveaway`), Stars - зачисление `stars // победителей` (`messageActionPrizeStars`, в истории - канал и `giveaway_post_id`). В канале: `messageMediaGiveawayResults` ответом на розыгрыш и `messageActionGiveawayResults`. Нет участников - `refunded`; Stars невостребованных призов возвращаются организатору.
- Предоплаченные розыгрыши (`create_prepaid_giveaway`) видны админам в `premium.getBoostsStatus`; бусты розыгрышей и подарочных кодов входят в число бустов канала (`gift_boosts`, записи в `getBoostsList`). `checkGiftCode` показывает канал-организатор, сообщение розыгрыша и получателя.
- Бусты за приз (`BOOSTS_PER_PREMIUM` 3 мес=4, 6=7, 12=14 за победителя; Stars - по тарифу на год) - значения оценочные, правятся в `giveaways.py`.

## Платное медиа (`paid_media.py`)
- `sendMedia` с `inputMediaPaidMedia` (1-10 фото/видео, 1..`VELKRYN_PAID_MEDIA_MAX_STARS`=10000 Stars): в каналах (админ) и для ботов в любом чате; пользователь в личном чате - `PEER_ID_INVALID`. Пересылка запрещена (`CHAT_FORWARDS_RESTRICTED`).
- Все выдачи сообщения (история, поиск, пуши) зависят от зрителя: отправитель, админы канала и купившие видят `messageExtendedMedia`, остальные - `messageExtendedMediaPreview` (размер, длительность, размытая миниатюра `photoStrippedSize`). Пуши персонализируются в `_personalize_out_flags`.
- Покупка: `getPaymentForm(inputInvoiceMessage)` -> `paymentFormStars`, `sendStarsForm`: списание, зачисление (канал - счёт `-channel_id`, виден админам через `getStarsTransactions(peer=канал)`; бот - его счёт; без комиссии), `updateMessageExtendedMedia` покупателю, `updateBotPurchasedPaidMedia` боту. В истории - `msg_id`, `extended_media`, `bot_payload`. `messages.getExtendedMedia` реализован.

## Прочее
- `gifts.store_stars/store_topup` принимают `store` и `txn`; `payments_ext` передаёт покупки в `store_receipts`. `__main__`: реестры `MEDIA_RESOLVERS`/`MEDIA_RENDERERS` для новых видов медиа. Тесты: `tools/tests/test_giveaways_paid_media_smoke.py` (131 проверка), `_receipts.py` (генератор чеков Play / App Store); старые тесты переведены на реалистичные чеки. Два падения `offer *` в `test_payments_final_smoke.py` были и до изменений.

---

# SFU: simulcast, SCTP data channel, SR/RR, оценка канала, TCP/IPv6/H.265 (`sfu.py`, новые `sctp.py`, `simulcast.py`, `rtcp.py`, `bwe.py`)

Раньше SFU пересылал все слои simulcast подряд, не поднимал data channel, не трогал SR/RR и не оценивал канал получателя. Теперь:

## SCTP data channel (`velkryn/sctp.py`)
- Свой SCTP (RFC 4960 + FORWARD-TSN, RE-CONFIG) без сторонних библиотек поверх DTLS (RFC 8261): INIT/INIT-ACK с подписанным cookie, COOKIE-ECHO/ACK, DATA с фрагментацией и сборкой, ordered/unordered, SACK с gap-блоками, T1/T3, fast retransmit, окно, HEARTBEAT, SHUTDOWN/ABORT, CRC32c. Порты 5000/5000, как у tgcalls.
- tgcalls и сервер оба «подключаются»: если клиент не прислал INIT за 0.5 с, INIT шлёт сервер; одновременные INIT (RFC 4960 5.2.1) разрешаются.
- `Dtls` получил `write()` и `on_data` (SSL_write / SSL_read для прикладных данных). DCEP (RFC 8832) отвечает ACK, если клиент открыл канал «в потоке»; иначе сообщения идут в поток 0 (tgcalls открывает канал с фиксированным id).
- Сообщения клиента: `ReceiverVideoConstraints` (`defaultConstraints`, `constraints{endpoint:{minHeight,maxHeight}}`, `onStageEndpoints`; старая форма `maxFrameHeight`), `ping`. Сервер шлёт: `SenderVideoConstraints` (`idealHeight` = самая высокая картинка, которую кто-то просит у отправителя, чтобы он выключал лишние слои) и `DominantSpeakerEndpointChangeEvent` (по `ssrc-audio-level`, `VELKRYN_GROUPCALL_DOMINANT=0` отключает). Хук `Sfu(on_datachannel=...)` для остальных сообщений.

## Simulcast (`velkryn/simulcast.py`)
- Группа `SIM` в join-параметрах распознаётся (слои от низкого к высокому, RTX из `FID`). Каждый получатель получает ОДИН непрерывный поток: SSRC всегда базовый (первый из SIM), номера пакетов (32-битный счётчик, ROC согласован), RTP-timestamp (разрыв при переключении берётся из NTP/RTP отображения SR, запасной вариант - время прихода) и VP8 PictureID/TL0PICIDX непрерывны.
- Слой выбирается на получателя: по ограничениям клиента (до первого сообщения - `VELKRYN_GROUPCALL_DEFAULT_HEIGHT`, 720), по тому, какие слои отправитель реально шлёт (молчит >2 с - не выбирается), по потерям из RR получателя (>10 % дважды - слой ниже, 8 спокойных RR - выше). Явный `maxHeight: 0` для endpoint ставит видео на паузу. Переключение только на ключевом кадре нового слоя (старый идёт до него), PLI уходит отправителю нужного слоя.
- NACK получателя отвечается по таблице «исходящий seq -> слой и исходный seq» из кэша отправителя; RTX слоя от отправителя разворачивается (RFC 4588) и идёт как обычный пакет; PLI/FIR получателя переводятся в слой, который он сейчас получает.

## SR / RR (`velkryn/rtcp.py`)
- SR отправителя запоминается и пересылается получателям, переписанным под их поток (SSRC, смещение timestamp, число пакетов/октетов пересланного потока) + SDES с одним CNAME на участника (синхронизация звука и видео); SR слоя, которого получатель не получает, не пересылается.
- Сервер сам шлёт отправителю RR раз в секунду (потери, кумулятивные потери, extended seq, jitter, LSR/DLSR - отправитель считает RTT). RR получателя разбирается: RTT через LSR/DLSR пересланного SR, доля потерь управляет слоем. `Sfu.stats()` показывает RTT, потери, слои, состояние SCTP.
## Канал вниз (`velkryn/bwe.py`)
- Каждому получателю SFU ставит СВОЙ transport-wide номер в расширении пакета (номер отправителя относится к его транспорту и получателю бесполезен); transport-cc фидбэк получателя разбирается (`parse_twcc`) и даёт скорость доставки, потери и рост задержки. AIMD-оценка: при росте очереди или потерях >10 % падает (85 % от скорости доставки / минус половина потерь), секунду держится, затем растёт ~8 %/с, но не выше 1.5 x скорость доставки + 100 кбит/с (чтобы малый поток самого SFU не раздувал оценку). Клиент, который фидбэк не шлёт, оценкой не ограничивается (решают ограничения и RR).
- Бюджет (оценка x 0.9 минус аудио и не-simulcast видео) делится между simulcast-видео получателя по одному шагу слоя, сначала on-stage; поднятие слоя требует запаса 15 % (гистерезис). Ограничение действует и на `SenderVideoConstraints`: отправителю не заказывают слой, который никто не сможет принять. В `Sfu.stats()` - `downlink` (оценка, скорость доставки, потери, состояние) и `alloc` по слоям.

## Кодеки
- VP8, VP9 (PictureID и TL0PICIDX переписываются, ключ = начало кадра без P на нижнем пространственном слое) и H.264 (переключение на SPS / IDR, в т.ч. внутри STAP-A и начало FU-A). Кодек по payload type берётся из `payload-types` join-параметров (VP8 с PT 100 известен всегда). Неизвестный кодек: слой переключается на границе кадра (маркер предыдущего пакета) после 1.5 с ожидания.

## Слой по умолчанию
- Пока клиент не прислал ограничения: 1 видео в звонке - 720p, до 4 - 360p, больше - 180p (как в сетке). `VELKRYN_GROUPCALL_DEFAULT_HEIGHT=<высота>` фиксирует значение.

## TCP, IPv6, H.265
- **ICE-TCP** (RFC 6544, пассивные кандидаты, кадрирование RFC 4571: 2 байта длины перед каждым STUN/DTLS/SRTP-пакетом) на `VELKRYN_GROUPCALL_TCP_PORT` (по умолчанию номер UDP-порта, `0` отключает; если порт занят - свободный, в ответе указан реальный). Нужен клиентам за файрволом, пропускающим только TCP. Всё выше сокета (ICE, DTLS, SCTP, SRTP) общее с UDP; выбранная клиентом TCP-пара сохраняется. Защита: соединение обязано прислать STUN с известным ufrag за 10 с (иначе закрывается, мусор и кадры больше MAX_PACKET закрывают сразу), простой 60 с, не больше 16 соединений с адреса и 2048 всего, получатель с переполненным TCP-буфером (1 МБ) теряет медиа-пакеты, а не копит их. При закрытии соединения пара освобождается и следующая ICE-проверка выбирает заново.
- **IPv6**: второй UDP-сокет на `::` (v6-only) на том же порту (`VELKRYN_GROUPCALL_IPV6=0` отключает); кандидат появляется, если задан `VELKRYN_PUBLIC_IP6` (или `VELKRYN_PUBLIC_IP` - v6-адрес); то же для TCP. В ответе кандидаты: udp4, udp6, tcp4, tcp6 с убывающим приоритетом (поле `tcptype` / `tcpType`). Единый выход пакетов - `Sfu.transport` (`_Mux`) отправляет через сокет, которому принадлежит адрес.
- **H.265**: ключ - IRAP (NAL 16..21) или VPS/SPS/PPS, одиночный, внутри aggregation packet (48) или начало FU (49); имена `H265`/`HEVC` в `payload-types`.
- **ssltcp** (pseudo-TLS libwebrtc, `AsyncSSLSocket`): тот же TCP-порт понимает и обычный ICE-TCP, и ssltcp. Если соединение начинается с фиксированного 72-байтного ClientHello (`80 46 01 03 01 ...`), сервер сверяет его байт в байт (иначе закрывает), отвечает фиксированным 79-байтным ServerHello и дальше работает обычное кадрирование RFC 4571. Настоящего шифрования здесь нет (его даёт DTLS-SRTP внутри); смысл в том, чтобы соединение выглядело как TLS для прокси и файрволов. Неполный hello отсекается тем же дедлайном первого пакета. В ответ добавляются кандидаты `ssltcp` (приоритет ниже обычного TCP); отключить объявление: `VELKRYN_GROUPCALL_SSLTCP=0`. Для прохода через файрволы удобно поставить `VELKRYN_GROUPCALL_TCP_PORT=443`.
- **RTP-расширения заголовка** (`normalize_ext`, `_send_media`): в ответе объявлены четыре (audio-level 1, abs-send-time 2, transport-cc 3, video-orientation 13). Всё, что отправитель положил сверх них (mid, rid, repaired-rid, playout-delay, dependency descriptor и т. д.), относится к его собственному состоянию и у получателя значило бы другое: такие элементы удаляются на входе (двухбайтная форма и блок чужого профиля пересобираются в однобайтную форму RFC 8285; битый блок отбрасывает пакет). abs-send-time и transport-cc есть в каждом пересылаемом пакете: если отправитель их не прислал, SFU добавляет их сам. Для каждого получателя abs-send-time пишется заново по часам SFU (часы отправителя получателю ничего не говорят), transport-cc - по счётчику SFU (как и раньше). audio-level и video-orientation передаются как есть: это свойства картинки и звука отправителя.
- **Dependency Descriptor и AV1** (`simulcast.py`, `sfu.py`): в ответ добавлено расширение dependency descriptor (id 12, только видео; отключить: `VELKRYN_GROUPCALL_DD=0`), оно сохраняется при нормализации. Элементы длиннее 16 байт (дескриптор со структурой шаблонов) пересобираются в двухбайтную форму RFC 8285. В `Forwarder` номер кадра дескриптора (16 бит) переписывается так же, как PictureID у VP8: после переключения слоя он продолжает нумерацию (по эпохам, поэтому ответы на NACK получают номер своей эпохи); id шаблонов и разности кадров относительны и несут структуру слоя в ключевом кадре, поэтому смещение нужно только номеру кадра. Кодек `av1` (имена `AV1` / `AV1X` в `payload-types`): точка переключения - бит N в aggregation header (Z сброшен) или дескриптор со структурой в первом пакете кадра.
- **SVC и временные слои внутри одного потока** (новый `velkryn/svc.py`, `simulcast.py`, `sfu.py`):
  - **Полный разбор dependency descriptor** (спецификация AV1 RTP, приложение A.8): структура шаблонов (spatial/temporal id, DTI, fdiffs, цепочки, render resolutions), active decode targets, пользовательские DTI кадра, кодирование `ns(n)`. Структура запоминается по потоку; дескриптор без структуры (3 байта) читается по ней; ошибка разбора не даёт «догадок».
  - **Слои** (`Source.layers`): рабочая точка каждого потока: decode target у DD, пара «пространственный <= s, временной <= t» у VP8 (TID, бит Y) и VP9 (SID/TID, бит U), один слой у остальных. Высота слоя берётся из render resolutions или делится пополам по пространственным слоям. Простой simulcast - по-прежнему один слой на поток. `ReceiverVideoConstraints`, оценка канала, потеря и пересчёт слоёв работают по этому списку без изменений в логике sfu.
  - **Отсечение кадров**: получатель с нижним слоем не получает кадры выше; вниз переходим сразу на границе кадра, вверх - на кадре-точке переключения (DD: DTI `switch`; VP8: бит Y; VP9: бит U / кадр без предсказания от прошлой картинки; ключевой кадр подходит всегда); если такого кадра нет `UPSWITCH_WAIT` (1 с), просим у отправителя ключевой кадр.
  - **Нумерация без дыр**: из sequence number, PictureID и frame number выбрасываются номера пропущенных пакетов/кадров (отсортированные списки по эпохам), получатель не видит потерь там, где их нет. Запоздавший пропущенный пакет, чей слот уже занят дырой, заполняется RTP-пакетом-паддингом (RFC 3550), NACK отображается обратно в номер входного пакета с учётом выброшенных.
  - **Автоматическое включение**: поток без SIM-группы, в котором появились слои (TID > 0 / SID > 0 / структура DD с несколькими decode targets), переводится на эту схему на лету; получатели, которые уже получали поток, подхватывают его без разрыва нумерации и без ожидания ключевого кадра. Retransmission-поток (RTX) такого отправителя разворачивается в исходные пакеты.
  - **Исправлено попутно**: у получателя, подключившегося к simulcast-отправителю в середине звонка (ROC отправителя > 0), первый пакет шёл с ненулевым ROC, а SRTP получателя начинает с нуля. Теперь первый пакет уходит с ROC 0 и тем же sequence number.

## Тесты
- `tools/tests/test_sfu_transport_smoke.py` 31/31: один звонок через UDP/IPv4, ICE-TCP, ssltcp и UDP/IPv6 (звук, SCTP, очистка после закрытия TCP, защита от мусора/больших кадров/молчаливых и избыточных соединений, неверный и неполный hello), расширения заголовка (удаление чужих, abs-send-time, transport-cc, добавление недостающих), H.265. `tools/tests/test_svc_unit.py` 32/32 (разбор DD по спецификации с побитовым энкодером в тесте, форвардер L1T3 / VP8 TID / VP9 SID: отсечение, переходы, паддинг, NACK, ROC), `tools/tests/test_sfu_svc_smoke.py` 14/14 (живой SFU: обнаружение слоёв, бесшовный переход, разные слои для двух получателей, возврат вверх), `tools/tests/test_dd_unit.py` 20/20: AV1 и dependency descriptor в форвардере (переключение, обёртка 16 бит, NACK по эпохам), двухбайтная форма блока расширений. `test_sfu_smoke` теперь читает payload по реальной длине заголовка: у пакетов появился блок расширений.
- `tools/tests/test_sctp_unit.py` 19/19 (потери 25 %, переупорядочивание, кросс-INIT, FORWARD-TSN, RE-CONFIG, CRC32c).
- `tools/tests/test_bwe_unit.py` 19/19: разбор transport-cc, оценка на модели канала (1 и 5 Мбит/с, ограниченный источник, потери), распределение слоёв, H.264/VP9/неизвестный кодек, слой по умолчанию.
- `tools/tests/test_sfu_simulcast_smoke.py` 56/56: настоящий DTLS/SRTP, три слоя, переключение без разрывов seq/PictureID/timestamp, SCTP в обе стороны, DCEP, SR/RR, RTT, потери -> слой, NACK, дыра в аплинке + RTX, пауза, SenderVideoConstraints, доминантный спикер, собственные transport-wide номера, фидбэк с ростом задержки -> нижний слой.
- `test_sfu_smoke.py` 34/34 без изменений.

---

# Прямые эфиры: приём RTMP и `stories.startLive`

- **Новый модуль `velkryn/rtmp.py`**: RTMP-сервер (порт `VELKRYN_RTMP_PORT`, по умолчанию 1935, `0` отключает; `VELKRYN_RTMP_HOST`). Простой handshake, чанки (в т.ч. фрагментированные, extended timestamp), AMF0 `connect / releaseStream / FCPublish / createStream / publish / deleteStream`. Адрес `rtmp://<PUBLIC_IP>:<порт>/s/<ключ>`; ключ выдаёт `phone.getGroupCallStreamRtmpUrl` (теперь и с `live_story=true`). Отказ: неверное приложение, неверный ключ (`NetStream.Publish.BadName`), нет ffmpeg. Защита: таймауты, лимит сообщения 8 МБ, не больше 32 соединений (`VELKRYN_RTMP_MAX_CONNECTIONS`), блокировка IP после 10 неверных ключей в минуту. Переподключение стримера с тем же ключом вытесняет старое соединение. `revoke=true` сразу отключает стримера по старому ключу.
- **Нарезка**: FLV уходит в ffmpeg (**нужен ffmpeg в PATH или `VELKRYN_FFMPEG`**), который режет его на независимые 1-секундные fMP4: видео (канал 1) и аудио отдельно. Видео перекодируется в H.264 ultrafast (`VELKRYN_RTMP_VIDEO_BITRATE`, по умолчанию 2500k), чтобы сегменты были ровно по секунде при любом GOP стримера; `VELKRYN_RTMP_VIDEO_COPY=1` копирует видео (тогда у стримера ключевой кадр раз в 1 с). Хранится последние 30 сегментов.
- **Просмотр**: `upload.getFile` понимает `inputGroupCallStream` (`time_ms` = начало сегмента, `scale=0`, `video_channel=1` для видео, без него аудио). Будущий сегмент даёт `TIME_TOO_BIG`, устаревший или чужой масштаб `TIME_INVALID`. `phone.getGroupCallStreamChannels` теперь возвращает реальный канал с `last_timestamp_ms`, пока идёт поток (пусто, если стримера нет). Работает и для RTMP-звонков каналов.
- **`stories.startLive`** (раньше всегда `MEDIA_INVALID`): создаёт историю с медиа `messageMediaVideoStream` (флаг `rtmp_stream`) и групповой звонок без чата, привязанный к истории (`group_calls.story_peer/story_id`, `stories.live_call_id`, колонки добавляются при старте). Кто смотрит, определяет приватность истории. Повтор с тем же `random_id` возвращает ту же историю, вторая живая история на том же пиру даёт `GROUPCALL_ALREADY_STARTED`. Без `rtmp_stream` звонок обычный (WebRTC через SFU, зрители заходят заглушенными). `phone.discardGroupCall` завершает эфир, история удаляется, зрителям уходит `storyItemDeleted`. Если стримера нет дольше `VELKRYN_LIVE_IDLE_TIMEOUT` (300 с), эфир завершается сам.
- Тест `tools/tests/test_rtmp_live_smoke.py` 36/36: настоящий ffmpeg публикует в сервер, сегменты проверяются ffprobe (h264 ~1 с, aac), диапазоны, ошибки, ключи, revoke, завершение эфира, мусор в протоколе. `test_groupcalls_smoke` 105/105, `test_sfu_smoke` 34/34, `test_calls_smoke` 161/161, `test_channels_smoke` 174/174. (`test_stories_smoke` падал на `activateStealthMode` и до этих правок.)
- **Не проверено с реальным клиентом** (Telegram/tdesktop/Android): формат сегментов и тайминги подогнаны под то, что делает клиент, но без живого клиента не сверялись. Нужно открыть порт RTMP (TCP) и выставить `VELKRYN_PUBLIC_IP`. Запись эфира, платные сообщения (`send_paid_messages_stars` даёт `STARS_INVALID`) и RTMPS не делались.

---

# Секретные чаты: файлы, скачивание, защита от спама запросами

- **Баг `discardEncryption(delete_history=true)`.** Удалялись все зашифрованные файлы на сервере, не привязанные к недоставленным сообщениям, то есть файлы всех остальных чатов. Теперь `encrypted_files.chat_id` (колонка добавляется при старте к старой базе), удаляются только файлы этого чата. Файлы, загруженные до правки (`chat_id` пуст), не удаляются никогда.
- **Скачивание.** `upload.getFile` / `getFileHashes` теперь понимают `inputEncryptedFileLocation` (раньше файл сохранялся, но отдать его было нечем, клиент получал `LOCATION_INVALID`). Нужны `id` + `access_hash` и участие в чате файла. Файл одного чата нельзя прикрепить в другой (`FILE_ID_INVALID`).
- **`requestEncryption`.**
  - Приватность: ключ `ChatInvite` («кто может добавлять меня в чаты») собеседника. Отказ даёт `USER_PRIVACY_RESTRICTED`. Отдельного ключа для секретных чатов в Telegram нет, выбор ключа это наше решение (`secret_chats.PRIVACY_KEY`).
  - Лимиты: не больше 30 новых чатов в час от одного пользователя (`VELKRYN_SECRET_REQ_PER_HOUR`) и 5 неотвеченных запросов одному человеку (`VELKRYN_SECRET_WAITING_PER_PEER`), иначе `FLOOD_WAIT_x`. Повтор того же `random_id` лимитами не блокируется.
- `test_secret_chats_smoke` 92/92 (было 78), `test_account_smoke` 93/93, `test_craft_smoke` 35/35.
- Не сделано: привязка загрузки к пользователю, который её сделал (файл по `inputEncryptedFileUploaded` берётся по `id`).

---

# Фикс: крафт заканчивался «Crafting Failed» (смешанные коллекции, нет ответа клиенту)

- Симптом: после появления «Craft» попытка из 4 подарков разных коллекций сразу показывала «Crafting Failed, 4 gifts were lost».
- Причина 1: сервер требовал подарки одной коллекции (`STARGIFT_CRAFT_INVALID`), а клиент разрешает смешивать. Теперь можно смешивать: новый подарок принадлежит коллекции случайного сожжённого, модель и узор берутся от сожжённых той же коллекции, фон от любого.
- Причина 2: `payments.craftStarGift` отдавал пустые updates. Клиент ждёт либо сообщение с новым подарком, либо `updateStarGiftCraftFail`. Теперь успех = служебное сообщение `messageActionStarGiftUnique` с `craft=true` (новый подарок появляется в профиле), провал = `updateStarGiftCraftFail`.
- `test_craft_smoke` 35/35 (+4: смешанные коллекции, успех, провал).
- Шанс: сумма шансов (n × 25 %, для 4 подарков 100 %). Не проверено на реальном клиенте.

---

# Фикс: пункт «Craft» не показывался в меню/на экране коллекционного подарка

- Симптом: на экране уникального подарка (Android) кнопки Transfer / Wear / Resell и меню (Pin, Copy Link, Share, Set as Theme, Transfer) есть, а «Craft» нет.
- Проверено: `help.getAppConfig` к этому не относится. В нём нет ключа, который включал бы крафт, а ключи подарков (`stars_gifts_enabled`, `stargifts_blocked` и др.) отдаются правильно (иначе не было бы и самого экрана подарков, Wear, Resell).
- Причина: сервер вообще не отдавал поля, по которым клиент решает показывать крафт: `starGiftUnique.craft_chance_permille` и `savedStarGift.can_craft_at` (а также `messageActionStarGiftUnique.can_craft_at`). Сами `payments.getCraftStarGifts` / `craftStarGift` работали, но клиент до них не доходил.
- Теперь (`gifts.py`, `payments_ext.py`):
  - `starGiftUnique.craft_chance_permille` = `VELKRYN_CRAFT_CHANCE_PER_GIFT * 1000` (по умолчанию 250), в том числе для готовых `starGiftUnique` из `grant_saved_gift`;
  - `savedStarGift.can_craft_at` и `messageActionStarGiftUnique.can_craft_at` = момент, с которого подарок можно жечь (не раньше `can_transfer_at`, как и проверяет `craft_gifts`; прошедшее время = «можно сейчас»).
- Тест `test_craft_smoke` 31/31 (+3 проверки полей), gifts 44/44, ext 90/90, final 65/67 (offer x2 падали и раньше).
- С реальным клиентом Android не проверено. Если «Craft» всё равно не появится, пришлите лог `getSavedStarGifts`; возможно, клиент требует ещё и минимум подарков одной коллекции (2) для кнопки.

---

# Журнал событий канала, постраничный searchGlobal, публичные репосты, TURN поверх TCP/TLS

## 1. `updates.getChannelDifference` теперь точный (пункты 4 и 5 из TODO.TXT)
- Раньше для каналов и супергрупп сервер на любой пробел в `pts` отдавал «последние N сообщений» и отдельно список удалённых. Правки, закрепы и удаление нескольких сообщений клиент не получал, а `pts_count` у удаления N сообщений не совпадал с приростом `pts`. Отсюда «каналы не синхронизируются, удаление не доходит».
- Новая таблица `channel_pts_events (channel_id, pts, pts_count, kind, message_id, payload, date)`, ключ `(channel_id, pts)`. Заполняет её **одно место**: `db.journal_channel_updates()`. Её вызывают `Client` при отправке любого результата RPC и `Server.push_to_users` при каждом пуше. Ни один из ~34 обработчиков, которые двигают `pts` канала, менять не пришлось. Запись идемпотентна, хранится до 20 000 событий на канал.
- `getChannelDifference` воспроизводит события по порядку: новые сообщения (свежий текст из БД), правки (`updateEditChannelMessage` с актуальным текстом), удаления, закрепы. Есть постраничность через `limit` (`final=False`, клиент спрашивает дальше).
- Откат на старый «снимок» только если цепочка событий не сходится (клиентский `pts` старше журнала, событие не записано) и для monoforum.
- `db.bump_chat_pts(chat_id, count=1)`: `pts` растёт на `pts_count` обновления. Исправлены удаление пачки сообщений, закреп и удаление темы форума, где прирост был 1, а `pts_count` равнялся N.
- Тест `tools/tests/test_chandiff_smoke.py` (14 проверок): журнал без пропусков, точный реплей, правка/удаление/закреп, постраничность, откат, идемпотентность, доступ.
- Не проверено с реальным клиентом. Если «Updating...» (пункт 5) зависит ещё от чего-то кроме канала, этой правкой оно не закрыто.

## 2. `messages.searchGlobal`
- Раньше игнорировал `offset_rate`/`offset_peer`/`offset_id`, `min_date`/`max_date`, `count` равнялся числу строк на странице.
- Теперь порядок `(date DESC, id DESC)`, страница «строго старше (offset_rate, offset_id)», `next_rate` отдаётся, пока страница полная, `count` равен общему числу совпадений, `min_date`/`max_date` работают. `limit` не больше 100.
- `getSearchResultsPositions` на самом деле уже реализован (запись «заглушка» в старом changelog устарела).

## 3. `stats.getMessagePublicForwards`
- Раньше всегда пусто. Теперь копии поста (`msg_fwd.src_msg_id`) в публичных каналах и супергруппах (с username), новые сверху, постраничность через `offset`/`next_offset`, `OFFSET_INVALID`, `MESSAGE_ID_INVALID`.
- В набор хелперов модуля статистики добавлен `row_to_tl_message`.

## 4. TURN поверх TCP и TLS
- `turn.py`: ту же логику STUN/TURN теперь принимают TCP-соединения (тот же порт, что у UDP, `VELKRYN_CALLS_TURN_PORT`) и TLS (`VELKRYN_CALLS_TURN_TLS_PORT` + `_CERT` + `_KEY`). Кадрирование по RFC 5766/4571, `ChannelData` дополняется до 4 байт, не-TURN байты закрывают соединение, лимит 16 соединений на IP, простой 10 минут. Закрытие управляющего соединения освобождает relay-порт. Релей к пиру по-прежнему UDP, как и просит WebRTC.
- Не сделано: TCP-аллокации (RFC 6062), IPv6, even-port.
- Тест `tools/tests/test_turn_tcp_unit.py` (13 проверок, реальные сокеты, TLS с самоподписанным сертификатом).

## 5. Эксплуатация и безопасность
- SQLite: `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`. Почти каждый запрос коммитится, и fsync каждого коммита блокировал event loop.
- При `VELKRYN_PUBLIC_IP` не из loopback сервер на старте предупреждает, если включён код входа по умолчанию `11111` и горячая перезагрузка (`jurigged`).
- Исправлен устаревший комментарий в `stories.startLive`.

## Что НЕ сделано и почему
- `stories.startLive`: нужен приём RTMP, его в проекте нет.
- SFU: transport-cc, симулкаст и SCTP data channel не добавлялись (на тот момент; позже добавлены, см. самый верхний раздел). Без настоящего клиента tgcalls проверить результат нечем.
- Случайный код входа по умолчанию: для нового номера нет канала доставки (системный чат есть только у существующих аккаунтов), поэтому значение по умолчанию осталось 11111 и добавлено предупреждение.
- Проверка серверной соли (`bad_server_salt`): риск несовместимости с клиентами без возможности их проверить.
- Перенос обращений к БД из event loop в потоки: слишком большая правка 9-тысячестрочного `__main__.py`, снижена только стоимость коммитов (WAL).
- `autotranslation` и `antispam` на сервере принуждать нечем: первое делает клиент через `translateText`, второе в Telegram закрытый классификатор.
- `join_request` и `participants_hidden` принуждаются уже давно (в предыдущем обзоре это было указано неверно).
- Старые падающие тесты не затронуты и воспроизводятся на исходном архиве: `account_biz` (hours), `auth` (bindTempAuthKey), `bots`, `messages_extra` (transcribeAudio), `messages_more` (quick reply), `payments_final` (offer x2), `reactions_polls`, `stories`.

---

# Подарок не показывался в «обложка профиля» (My Gifts)

- **Главная причина (по логу клиента):** Android шлёт `getSavedStarGifts` с `exclude_upgradable=True` и `exclude_unupgradable=True` одновременно (так он просит «только коллекционные»). Сервер применял `can_upgrade=0` и `can_upgrade=1` к любому подарку, поэтому ответ всегда был пустым (`count=0`). Теперь эти фильтры касаются только обычных подарков, а коллекционные проходят оба.

- Симптом: на экране выбора обложки профиля «You don't have any gifts you can use as profile covers», хотя подарок есть.
- Причина 1: `payments.getSavedStarGifts` игнорировал флаг `peer_color_available` (так клиент просит только подарки, годные в обложку) и отдавал всё подряд, в том числе обычные неулучшенные подарки без `peer_color`.
- Причина 2: уникальные подарки, добавленные через `grant_saved_gift` (готовый `starGiftUnique`), не получали `peer_color` / `theme_available`, а `gift_looks.look()` и `gift_row()` их не понимали (поиск шёл только по `uid`), поэтому и обложка/статус для них не работали.
- Теперь: с `peer_color_available` отдаются только уникальные подарки, у которых есть `peer_color`; для готовых `starGiftUnique` `peer_color` и `theme_available` строятся из их model/pattern/backdrop; `gift_row()` находит их и по `id`.
- Обычный `starGift` с `upgrade_stars` теперь отдаётся с `peer_color_available` (схема Layer 227 это поле знает); в лог пишется строка `getSavedStarGifts peer_color_available ...` с числом найденных подарков.
- Важно: обычный (не улучшенный) подарок обложкой быть не может, как и у настоящего Telegram. Сначала его нужно улучшить до коллекционного (Upgrade), после этого он появится в списке.
- Тест `test_craft_smoke` 26/26 (добавлены проверки фильтра и готового уникального подарка), `test_gifts_smoke` 44/44, `test_payments_ext_smoke` 90/90, `test_account_smoke` 93/93. Падения `test_payments_final` (offer x2) были и до правки. С реальным клиентом Android не проверялось.

---

# Фикс: «Wear» подарка (`EMOJI_STATUS_INVALID`) и обложка профиля из подарка

- Симптомы: при «Wear» подарка сервер отвечал `EMOJI_STATUS_INVALID` на `account.updateEmojiStatus` (`inputEmojiStatusCollectible`), поэтому после перезапуска приложения статус пропадал (клиент показывал его только локально); экран обложки профиля писал «You don't have any gifts you can use as profile covers».
- Причина: коллекционные статусы и цвета не были реализованы (в коде стояло «collectible gifts do not exist on this server»), а у `starGiftUnique` не было `peer_color`, по которому клиент решает, что подарок годится в обложку.
- Теперь (`velkryn/gift_looks.py`):
  - `account.updateEmojiStatus(inputEmojiStatusCollectible)` сохраняет статус (`users.emoji_status_collectible`, `until`), если подарок уникальный и ваш; иначе `EMOJI_STATUS_INVALID`. Premium для коллекционного статуса не требуется. В `user.emoji_status` отдаётся `emojiStatusCollectible` (модель, узор, цвета фона, title, slug) - значит, переживает перезапуск. Если подарок передан, продан или сожжён, статус пропадает сам.
  - `account.updateColor(inputPeerColorCollectible)` для имени и для обложки профиля (`for_profile`); в `user.color` / `user.profile_color` отдаётся `peerColorCollectible`; чужой подарок -> `COLLECTIBLE_INVALID`. Обычный цвет сбрасывает подарок и наоборот.
  - `starGiftUnique` теперь содержит `peer_color` и `theme_available`: именно по ним клиент находит подарки для обложки профиля и для темы чата.
  - `account.getCollectibleEmojiStatuses` отдаёт ваши уникальные подарки как коллекционные статусы.
- Тест `test_craft_smoke` 22/22 (добавлены wear, обложка, чужой подарок, снятие статуса).
- Не проверено с реальным клиентом Android; подарки, добавленные в обход магазина через `grant_saved_gift` (готовый TL без model/pattern/backdrop), как статус/обложка не поддерживаются.

---

# Ещё 9 упрощённых методов -> рабочие (вторая пачка этой правки)

1. `payments.craftStarGift` + 2. `payments.getCraftStarGifts`: крафт подарков. `getCraftStarGifts(gift_id)` отдаёт уникальные подарки пользователя этой коллекции, не выставленные на продажу. `craftStarGift` сжигает 2-4 таких подарка; с вероятностью 25 % за подарок (`VELKRYN_CRAFT_CHANCE_PER_GIFT`) создаётся новый уникальный подарок коллекции (модель/узор/фон наследуются от сгоревших, новый номер и slug), иначе подарки просто сгорают. Ошибки: `STARGIFT_CRAFT_INVALID`, `SAVED_ID_INVALID`, `STARGIFT_NOT_UNIQUE`, `STARGIFT_RESELL_LISTED`, `STARGIFT_TRANSFER_TOO_EARLY_n`.
3. `account.getUniqueGiftChatThemes` (+ `messages.setChatTheme` с `inputChatThemeUniqueGift`): темы чатов из своих уникальных подарков (цвета фона подарка, день/ночь), hash/NotModified, пагинация. Тема хранится как `gift:<slug>`, в чате и в `messageActionSetChatTheme` отдаётся `chatThemeUniqueGift`. Чужой/несуществующий slug -> `THEME_INVALID`.
4. `messages.requestUrlAuth` + 5. `messages.acceptUrlAuth`: вход через Telegram. Кнопка `keyboardButtonUrlAuth` бота (теперь с уникальным `button_id`) или ссылка с доменом бота (`url_auth.register_bot_domain(bot_id, domain)`). Первый заход -> `urlAuthResultRequest`, `acceptUrlAuth` запоминает разрешение (и `write_allowed`) и возвращает ссылку с `#tgAuthResult=` (id, first_name, last_name, username, auth_date, hash = HMAC-SHA256 по токену бота, как проверяет сайт с Login Widget); повторный заход -> сразу `urlAuthResultAccepted`. Бота/домена нет -> `urlAuthResultDefault`. Новый модуль `velkryn/methods/messages/url_auth.py`.
6. `messages.getStickerSet_71`: раньше всегда `STICKERSET_INVALID`; теперь тот же поиск набора, что у `getStickerSet`.
7. `channels.getSendAs`, `messages.saveDefaultSendAs`, параметр `send_as` в отправке: в супергруппе можно писать от имени самой группы (анонимный админ: создатель или админ с правом `anonymous`) и от имени привязанного канала (если вы его админ). Сообщение хранится с `messages.send_as_chat_id` и показывается с `from_id=peerChannel`; настоящий автор остаётся в `from_user_id` (права, slowmode, удаление). Сохранённый по умолчанию отправитель применяется, когда `send_as` не указан; `channelFull.default_send_as` его отдаёт. Чужой отправитель -> `SEND_AS_PEER_INVALID`. Модуль `velkryn/send_as.py`.
8. `channels.searchPosts` с `allow_paid_stars`: теперь списывает 10 Stars за запрос сверх бесплатной суточной квоты (`BALANCE_TOO_LOW`, если не хватает); повтор того же запроса бесплатный. Раньше Stars не списывались.
9. `stats.getBroadcastStats` и `stats.getMessageStats`: реальные просмотры (`msg_views`, теперь с датой), репосты (`msg_fwd`) и реакции: счётчики последних постов, средние на пост (текущий период / предыдущий), графики «Views / Shares» по дням, просмотры по часам, просмотры по источнику, реакции по эмодзи. Остаются нулевыми то, чего сервер не знает: источники подписчиков, языки, mute-rate.
10. `photos.uploadProfilePhoto` с `video`: видео-аватарки. Принимается mp4 (до 10 МБ, `VIDEO_FILE_INVALID` иначе); кадр берётся из `file`, а если его нет - вырезается ffmpeg (нужен `ffmpeg`, иначе `PHOTO_FILE_MISSING`). Фото получает `video_sizes` (тип `u`), `has_video` включается.

- Тесты: новые `test_craft_smoke` (13), `test_urlauth_smoke` (7), `test_video_avatar_smoke` (5), `test_send_limits_smoke` (25: slowmode, join_to_send, архив, ReplyTo/Pinned, send_as, платный searchPosts); в `test_chatlists_stats_smoke` добавлены проверки реальных счётчиков (66), в `test_channels_smoke` - Stars за searchPosts (174), `test_payments_final_smoke` - новые коды крафта. Остальные тесты дают те же результаты, что на исходном архиве (падения `test_payments_final` offer x2, `test_messages_more` quick-reply, `test_messages_extra` transcribeAudio, `test_bots` emoji_status были и до правок; `test_sync` не запускается без настоящего `tgcrypto`).
- Намеренно не сделано: `messages.getEmojiGameInfo` (игра идёт на ставки в TON, а TON-кошелька и учёта TON на сервере нет: честный ответ `emojiGameUnavailable`), `smsjobs.*` (по вашему указанию), `stories.startLive`, CDN-методы, `getExtendedMedia`, `stats.loadAsyncGraph`.
- Ограничение send_as: если у получателя в `chats` ответа нет привязанного канала-отправителя, клиент может показать его как «неизвестный чат» до первой загрузки канала.

---

# Архив в `getDialogs` и `inputMessageReplyTo` / `inputMessagePinned` в `channels.getMessages`

- `messages.getDialogs` раньше игнорировал `folder_id`: архив (`folders.editPeerFolders`) только хранился. Теперь основной список (`folder_id` 0 / не задан) не показывает архивные диалоги, `folder_id=1` отдаёт только архив, у диалогов стоит `folder_id`.
- `channels.getMessages`: `inputMessageReplyTo` отдаёт сообщение, на которое отвечает данное, `inputMessagePinned` - последнее закреплённое. `inputMessageCallbackQuery` по-прежнему «нет такого» (запросы не хранятся).
- Тесты: `test_send_limits_smoke` 13/13 (добавлены архив, ReplyTo, Pinned).
- Не сделано: `send_as` (`channels.getSendAs` отдаёт только сам аккаунт; анонимный админ и привязанный канал требуют отдельной модели отправителя).

---

# Slowmode и join_to_send теперь действуют; hash у групп эмодзи

- Раньше `channels.toggleSlowMode` и `toggleJoinToSend` только сохраняли значение, при отправке оно не проверялось (в списке ограничений: «join_to_send и slowmode не принуждаются при отправке»). Новый `velkryn/send_limits.py` оборачивает первый обработчик `messages.sendMessage / sendMedia / sendMultiMedia / forwardMessages / sendInlineBotResult`: обычный участник группы получает `SLOWMODE_WAIT_<сек>` (420), пока не прошёл интервал; создатель и админы освобождены; не участник группы обсуждения при включённом `join_to_send` получает `CHAT_GUEST_SEND_FORBIDDEN`.
- `messages.getEmojiGroups / getEmojiStatusGroups / getEmojiProfilePhotoGroups / getEmojiStickerGroups`: раньше всегда `hash=0`. Теперь настоящий hash и `messages.emojiGroupsNotModified` при совпадении.
- Тест `tools/tests/test_send_limits_smoke.py` (8 проверок); channels 173/173, discussion 31/31, messages_ext 74/74, system_bots 7/7, stub_removal 41/41 и 28/28.
- Остаются как есть намеренно (честный ответ, а не пустышка): `stories.startLive` (нет RTMP), `upload.getCdnFile/reuploadCdnFile/getCdnFileHashes`, `help.getCdnConfig` (нет CDN), `messages.getExtendedMedia` (платного медиа нет), `stats.loadAsyncGraph`.
- Запуск проверялся на заглушках `uvloop/tgcrypto/loguru/icecream`, с реальным клиентом не проверялось.

---

# Системные боты (BotFather, PremiumBot, Stickers, SpamBot) не отвечали на команды

- Причина 1: ответ бота уходил клиенту как `updateNewMessage` с `pts=0` и ничего не записывал в журнал pts. Клиент считал такой апдейт уже применённым и выбрасывал его, а `updates.getDifference` восстановить сообщение не мог. Теперь `system_accounts.send_text` выделяет настоящий pts (`db.alloc_user_pts(..., message_id=...)`), как обычная отправка личного сообщения. Это же чинит код входа от «Telegram» (777000).
- Причина 2: `premium_gate.install` вставлял охранник отдельным первым элементом цепочки `messages.sendMessage` / `sendMedia` / `sendMultiMedia`. Модули, которые вызывают `handlers[name][0]` напрямую (`messages.startBot`, отложенные и quick-reply отправки, bot web-view), получали от охранника `None`: кнопка «Start» отвечала «Not implemented», а бот ничего не получал. Теперь охранник оборачивает первый обработчик, а не стоит перед ним.
- Новый тест `tools/tests/test_system_bots_smoke.py` (7 проверок): на исходном коде 3/7, после правки 7/7. `test_premium_gate_unit`, `test_stub_removal_smoke` 41/41, `test_account_smoke` 93/93 проходят. `test_bots_smoke` раньше падал на проверке `updateBotCommands` (тот же дефект), теперь доходит до проверки статуса эмодзи, где падает по не связанной причине (`user.emoji_status`).
- Обычных (пользовательских) ботов через Bot API не проверял; общая часть (`startBot`) исправлена.

---

# Подарки: неверный бит `sold_out` в `starGift`

- В схеме `sold_out`, `first_sale_date` и `last_sale_date` стоят на одном флаге (`flags.1`). Сервер писал даты продаж и у НЕ распроданных подарков (после первой покупки), поэтому клиент читал такой подарок как `sold_out`. Теперь даты пишутся только у распроданных (и всегда обе), у остальных бит не ставится.
- Сверка со списком изменений слоёв 223-225: конструкторы подарков (`starGift`, `messageActionStarGift`, `savedStarGift`), `messageService`, `document` в них не менялись; менялись `message` (`from_rank`), `userFull`, `chatParticipant*`, `poll`. В ответе на `payments.sendStarsForm` их нет, так что несовпадения схемы 223 как причины зависания по схеме не видно.
- Тесты gifts 44/44, payments 50/50, ext 90/90, final 67/67.

---

# Покупка подарка висела на загрузке (вечный спиннер), хотя Stars списывались

- Причина: `sync_updates` (рассылка апдейтов после мутации) отправляла `updates` на все сокеты аккаунта, кроме самого запрашивающего. Приложение держит несколько сокетов на одном `auth_key`, и соседний сокет получал `updateNewMessage` РАНЬШЕ, чем запросивший получал `rpc_result` на `payments.sendStarsForm` (в логе: `push updates -> user N: live_conns=1 delivered=1` прямо перед ответом). Клиент не мог связать пуш со своей отправкой и ждал ответа вечно; после перезахода всё приходило через `getDifference`/профиль. Та же причина, что раньше была у `stories.sendStory`.
- Исправлено в `__main__.py`: `sync_updates` вызывает `push_to_users(..., exclude_same_session=True)`. Это закрывает сразу все подарочные сценарии (отправка, апгрейд, трансфер, перепродажа, Premium за Stars) и любые другие методы, которые рассылают апдейты через `sync_updates`.
- Проверено воспроизведением (два сокета одной сессии, покупка подарка): до правки соседний сокет получал 1 пуш, после - 0; другие аккаунты и устройства (другой `auth_key`) получают апдейт как раньше. Тесты gifts 44/44, payments 50/50, ext 90/90, final 67/67.
- Стикеры подарков в профиле (серый силуэт): на стороне сервера воспроизвести не удалось - документ в `payments.getSavedStarGifts` байт-в-байт совпадает с документом из магазина, `upload.getFile` отдаёт валидный .tgs. Если силуэт останется и после этой правки, пришлите кусок лога с `upload.getFile` по этому подарку.

---

# Реальный каталог подарков из Telegram

- `tools/download/gifts.py`: своим аккаунтом (Telethon, QR-вход, как у остальных download-скриптов) вызывает `payments.getStarGifts` и сохраняет обычные подарки в `data/gifts/` (json + анимация). Уникальные и аукционные пропускаются.
- `tools/import_downloaded_assets.py --only gifts`: кладёт их в `star_gifts` (ключ `tg<id>`, повторный запуск ничего не дублирует). Тираж у лимитных подарков берётся реальный, остаток = тираж. Модели/фоны для апгрейда генерируются, а не копируются.
- Проверено на фейковом файле, с настоящим Telegram не запускалось.

# Магазин подарков не показывался в приложении (Android): `help.getAppConfig`

- Причина: `help.getAppConfig` отвечал голым `jsonObject`. По схеме (и в Layer 223) ответ - `help.AppConfig`: `help.appConfig#dd18782e hash:int config:JSONValue` или `help.appConfigNotModified#7cde641d`. Клиент такой ответ не разбирал и молча отбрасывал весь конфиг, поэтому ключи `stars_gifts_enabled`, `stargifts_blocked`, `stargifts_message_length_max`, лимиты Premium и т.д. до него не доходили, а точки входа в магазин (кнопка подарка в профиле/меню чата, экран Gift Premium or Stars) не включались. `payments.getStarGifts` при этом ни разу не вызывался, а в логах оставался только `payments.getStarsRevenueStats` (экран Stars).
- Исправлено в `__main__.py`: теперь возвращается `help.appConfig` с `hash` (crc32 от содержимого), а при совпадающем `hash` от клиента - `help.appConfigNotModified`.
- Layer 223: в `payments.getResaleStarGifts` добавлен флаг `stars_only:flags.5?true` (`tools/resources/api.tl` и `velkryn/tl/generated/api_tl.py`). Все лоты перепродажи на этом сервере продаются за Stars, поэтому фильтр ничего не отсекает.
- Тесты `test_gifts_smoke` и `test_payments_final_smoke` читают конфиг через `.config.value` (раньше проверка подтверждала неверную форму ответа). Прогон на заглушках: gifts 44/44, payments 50/50, ext 90/90, final 67/67, profile 115/115, premium_gate и premium_limits OK. `test_sync_smoke` падает и на исходном архиве (`messages.sendMessage: no result` на заглушках), к правке не относится.
- Не проверено с реальным клиентом Android. Не сделано из Layer 223: конструктор `message#3ae56482` (`from_rank`), `chatParticipant*`/`channelParticipant*` с `rank`, `messages.editChatCreator` и др. - схема проекта по-прежнему на 222 с частичными добавками.

# Подарки и Stars: настоящая логика (`methods/payments/gifts.py`)

Раньше каталог подарков был пустым, отправлять/апгрейдить/перепродавать подарки было нельзя, Stars нельзя было получить. Теперь:
- **Магазин**: `payments.getStarGifts` отдаёт реальный каталог (15 подарков, стикеры генерируются как Lottie-`.tgs`, поэтому магазин полный на пустой базе), `hash`/`NotModified`; лимитные подарки с тиражом (`availability_remains/total`, `sold_out`, даты продаж), `checkCanSendGift` (Ok/Fail: только для Premium, распродан).
- **Отправка** (`getPaymentForm` + `sendStarsForm`/`sendPaymentForm` c `inputInvoiceStarGift`): проверки (чёрный список, Premium-only, тираж, баланс, длина сообщения), списание Stars, -1 к тиражу, подарок попадает в профиль получателя, в чат приходит `messageActionStarGift` (живые апдейты обоим). `hide_name` скрывает отправителя и текст только у посетителей профиля. `include_upgrade` предоплачивает апгрейд.
- **Получатель**: `saveStarGift`, `convertStarGift` (возврат 85 % Stars, окно 90 дней `VELKRYN_GIFT_CONVERT_DAYS`, сообщение в чате обновляется `updateEditMessage`).
- **Апгрейд** в уникальный `starGiftUnique` (`upgradeStarGift`, `inputInvoiceStarGiftUpgrade`, предоплата отправителем `inputInvoiceStarGiftPrepaidUpgrade`, `...DropOriginalDetails`): модель/узор/фон по редкости, номер, slug (`LuckyStar-1`), «оригинальные детали» по `keep_original_details`; `getStarGiftUpgradePreview/Attributes` настоящие.
- **Уникальные**: `transferStarGift` / `inputInvoiceStarGiftTransfer` (комиссия `VELKRYN_GIFT_TRANSFER_STARS`, по умолчанию 25), `updateStarGiftPrice` (лист на продажу, минимум 125), покупка `inputInvoiceStarGiftResale` (продавцу 80 % - `VELKRYN_GIFT_SELLER_PERMILLE`), `getResaleStarGifts` с фильтрами/сортировкой/счётчиками атрибутов, `getUniqueStarGiftValueInfo` по реальным продажам, `getUniqueStarGift`.
- **Stars**: пополнение и подарок Stars через `assignAppStoreTransaction`/`assignPlayMarketTransaction` (`inputStorePaymentStarsTopup/StarsGift`; квитанция не проверяется, как у Premium; **`VELKRYN_STARS_STORE_TRUST=0` выключает** - тогда Stars начисляет оператор), Premium другу за Stars (`inputInvoicePremiumGiftStars`, 3/6/12 мес = 1000/1500/2500), история кошелька с метаданными (`gift`, `stargift`, `stargift_upgrade`, `stargift_resale`, `premium_gift_months`, источник App Store).
- Прочее: `userFull.stargifts_count`; `savedStarGift.msg_id` теперь id сообщения в чате (раньше - внутренний id); поля `can_transfer_at`, `gift_num`, `prepaid_upgrade_hash`.
- Оператор: `tools/stars_admin.py` (баланс, начисление, список/добавление подарков, пополнение тиража, выдача подарка), функции `add_gift`, `restock_gift`, `give_gift`.
- Экран «Gift Premium or Stars» в приложении: Premium-карточки (`inputInvoicePremiumGiftCode`) теперь оплачиваются Stars (раньше запрос шёл в платёжную форму с картой и молча падал); `help.getAppConfig` получил ключи `stars_gifts_enabled`, `stargifts_blocked`, `stargifts_message_length_max` и др.; в `userFull` включён `display_gifts_button`.
- Не сделано: аукционы, офферы, крафт, подарки каналам, вывод в TON/Fragment. С реальным клиентом Telegram не проверялось.
- Тесты: новый `tools/tests/test_gifts_smoke.py` (42 проверки полного пути: пополнение, отправка, конвертация, апгрейд, трансфер, перепродажа, Premium за Stars); `test_payments_*` обновлены (магазин не пуст, пополнение Stars работает). Прогон на заглушках `uvloop/tgcrypto/loguru`; остальные smoke-тесты дают те же результаты, что и до изменений.

# Снято ещё 15 заглушек (вторая пачка)

16. `help.getTermsOfServiceUpdate`: раньше всегда «пусто». Теперь при `VELKRYN_TOS_TEXT` каждому аккаунту предлагаются условия один раз (`help.acceptTermsOfService` запоминает), смена текста спрашивает всех заново; `VELKRYN_TOS_MIN_AGE` - подтверждение возраста.
17. `help.getAppUpdate`: раньше всегда `noAppUpdate`. Теперь объявление обновления из `VELKRYN_APP_UPDATE` (JSON: `version`, `text`, `url`, `id`, `can_not_skip`).
18. `help.saveAppLog`: раньше выбрасывал события. Теперь пишет в `app_log_events` (последние 1000 на пользователя).
19. `help.getInviteText`: раньше смайлик-кит. Теперь `VELKRYN_INVITE_TEXT`.
20. `messages.getEmojiURL`: раньше жёсткая ссылка. Теперь шаблон `VELKRYN_EMOJI_TRANSLATE_URL` (`{lang}` - код языка).
21. `account.getDefaultProfilePhotoEmojis`, 22. `getDefaultGroupPhotoEmojis`, 23. `getDefaultBackgroundEmojis`: раньше пустые списки. Теперь кастомные эмодзи из установленных наборов эмодзи, с `hash` / `emojiListNotModified`.
24. `account.getChannelDefaultEmojiStatuses`: раньше пусто. Теперь те же эмодзи, что у статусов по умолчанию. (`getChannelRestrictedStatusEmojis` пуст намеренно: ничего не запрещено.)
25. `stories.sendReaction`: флаг `add_to_recent` игнорировался. Теперь реакция попадает в «недавние» (`messages.getRecentReactions`).
26. `messages.getWebPagePreview` и 27. `messages.getWebPage`: раньше всегда пустой предпросмотр (`getWebPage` ещё и отвечал неверным типом `webPageEmpty`). Новый `velkryn/link_preview.py`: сервер сам читает страницу и берёт og:title/description/site_name. ВЫКЛЮЧЕНО по умолчанию, включается `VELKRYN_LINK_PREVIEWS=1`. Защита: только http/https, адрес должен быть публичным (loopback/частные/link-local не загружаются, проверка на каждом редиректе), до 3 редиректов, таймаут 5 с, до 512 КиБ, только text/html, кэш на час. Фото не скачиваются. Остаточный риск: между проверкой DNS и запросом есть короткое окно (DNS rebinding); включайте, понимая это.
28. `connection.py`, `TCPObfuscated.send/recv/close` (были `...`): теперь делегируют настоящему транспорту.
29. `connection.py`: `assert False, "idk, tcpfull maybe?"` при неизвестном теге obfuscated-транспорта заменён на предупреждение и разрыв соединения.
30. `server.py`: недостижимый `assert results, "TODO: rpc_error"` убран.
- Тесты: `tools/tests/test_stub_removal2_smoke.py` (28 проверок, включая локальный HTTP-сервер для предпросмотра и проверку, что loopback не загружается); `test_transports_obfuscated_unit.py` дополнен проверкой делегирования и неизвестного тега.

# Снято 15 заглушек (раньше отвечали пустышкой / `true` / TODO)

1. `connection.py`, `TCPIntermediate.recv`: TODO про лимит размера кадра сделан. Кадр больше `VELKRYN_MAX_FRAME_BYTES` (по умолчанию 16 МиБ) закрывает соединение, а не ждёт гигабайты (общая проверка `_check_frame_length`).
2. `connection.py`, `TCPIntermediateObfuscated` («Garbage, probably doesn't work»): длина кадра шла открытым текстом. Теперь шифруется весь поток, как в спецификации MTProto.
3. `connection.py`, `TCPPaddedIntermediateObfuscated`: пометка «Garbage» снята. Код проверен клиентом по спецификации (длина с паддингом шифруется вместе с данными), добавлена та же проверка размера кадра.
4. `messages.setTyping`: раньше всегда `true` и ничего не рассылал. Теперь `updateUserTyping` / `updateChatUserTyping` / `updateChannelUserTyping` уходят собеседнику или участникам (не больше 200), проверки `PEER_ID_INVALID`, `USER_IS_BLOCKED`, `CHAT_WRITE_FORBIDDEN`; в каналах-вещателях не рассылается.
5. `account.updateStatus`: раньше `true` без эффекта. Теперь `offline=true` фиксирует «был(а) в сети» (колонка `users.presence_offline`, активность его не двигает), `offline=false` возвращает «онлайн»; контактам уходит `updateUserStatus` с учётом приватности.
6. `messages.uploadEncryptedFile`: раньше `encryptedFileEmpty` («секретные чаты не поддерживаются», хотя они есть). Теперь файл сохраняется в `encrypted_files` и возвращается `encryptedFile`, который потом можно отправить через `sendEncryptedFile` по id.
7. `messages.getSplitRanges`: раньше пустой список. Теперь диапазоны id сообщений аккаунта по 1000 штук.
8. `messages.getSearchResultsPositions`: раньше `count=0`. Теперь позиции найденных сообщений (`offset` = сколько совпадений новее), учитываются фильтр, `offset_id`, `limit`; закреплённые тоже.
9. `messages.getSuggestedDialogFilters`: раньше пусто. Теперь заготовки папок (Unread, Personal, Groups, Channels, Bots), которых у пользователя ещё нет.
10. `stories.report`: раньше «принято» без записи. Теперь тот же сценарий, что у `messages.report` (выбор причины, комментарий для «Other»), жалоба пишется в `story_reports`; чужие/удалённые истории и свои - ошибки.
11. `help.getRecentMeUrls`: раньше пусто. Теперь ссылки t.me из `referer` и последних сообщений пользователя; на известных пользователей/чаты приходят объекты.
12. `payments.getStarsGiveawayOptions`: раньше пустой список. Теперь тарифы розыгрышей (1000/2500/5000/10000 Stars, бусты, варианты числа победителей и приз на человека).
13. `messages.getEmojiKeywordsLanguages`: раньше пусто. Теперь отвечает запрошенными языками, пока есть ключевые слова эмодзи из стикеров (индекс общий для всех языков).
14. `help.getNearestDc`: раньше страна всегда `US`. Теперь страна по адресу клиента из `VELKRYN_GEO_NETS` (`203.0.113.0/24=DE,10.0.0.0/8=RU`), иначе `VELKRYN_COUNTRY`.
15. `account.getDefaultEmojiStatuses`: раньше пусто. Теперь кастомные эмодзи из установленных наборов эмодзи, с `hash` / `NotModified`.
- Тесты: `tools/tests/test_stub_removal_smoke.py` (41 проверка по пунктам 4-15), `tools/tests/test_transports_obfuscated_unit.py` (2, 3, 1; клиент по спецификации). `test_payments_smoke`: ожидание «опции розыгрышей пусты» заменено на проверку тарифов.
- Не проверено с реальным клиентом Telegram; прогон на заглушках `tgcrypto`/`uvloop`/`loguru`.

# Premium: лимиты и перепроверка

- Лимиты (`premium.py`, `LIMITS`): каналы/супергруппы, в которых состоит пользователь, 500 / 1000 (`CHANNELS_TOO_MUCH` при `createChannel`, `joinChannel`, вступлении по ссылке `importChatInvite`; при `inviteToChannel` приглашённый с полным лимитом попадает в `missingInvitee`); публичные каналы/группы, которыми владеет пользователь, 10 / 20 (`CHANNELS_ADMIN_PUBLIC_TOO_MUCH` при `channels.updateUsername`); чатов в папке 100 / 200 (раньше 200 всем, `messages.updateDialogFilter`).
- `help.getAppConfig`: имена ключей приведены к настоящим (`reactions_user_max_default/premium`, `upload_max_fileparts_default/premium` вместо `*_limit_*`); добавлены `channels_limit_*`, `channels_public_limit_*`, `dialog_filters_chats_limit_*`.
- Гейт перепроверен по схеме (`effect`, `period`, `color`, `title`, `business_*`): имена полей совпадают. Тесты без сервера и без tgcrypto: `tools/tests/test_premium_gate_unit.py` (26 проверок: запрет без Premium, очистка разрешена, незалогиненный проходит к штатному обработчику) и `test_premium_limits_unit.py` (границы лимитов, ключи app config) - оба проходят.

# Premium: бусты и закрытые функции (раньше были доступны всем)

Причина: премиум-проверки были разбросаны по обработчикам, часть функций их не имела вообще. Бусты выдавались всем аккаунтам (по 4 слота).
- Бусты (`methods/stats/stats_boosts.py`): слоты есть только у Premium. Без Premium `getMyBoosts` пуст, `applyBoost` отвечает `PREMIUM_ACCOUNT_REQUIRED`, занятые слоты освобождаются. Буст считается в каналe, только пока у владельца действует Premium (кончился Premium - буст пропал).
- Новый `velkryn/premium_gate.py`: единый гейт перед обработчиками, ответ `400 PREMIUM_ACCOUNT_REQUIRED`: Business (`updateBusinessWorkHours/Location/GreetingMessage/AwayMessage/Intro`, `updateConnectedBot`, `createBusinessChatLink`, быстрые ответы `editQuickReplyShortcut`/`sendQuickReplyMessages`), теги папок (`toggleDialogFilterTags`, цвет в `updateDialogFilter`), теги сохранённых (`updateSavedReactionTag` с названием), `transcribeAudio`, `stories.activateStealthMode`, истории на 48 ч, эффекты сообщений (`effect` в `sendMessage/sendMedia/sendMultiMedia`), приватность голосовых (`setPrivacy`) и «писать мне только контактам и Premium» (`setGlobalPrivacySettings`). Снять/очистить настройку можно и без Premium. Подключается в `__main__.py` после регистрации всех модулей.
- Цвета имени 7+ (`account.updateColor`) - только Premium; профильные цвета, фон-эмодзи и эмодзи-статус больше не показываются у пользователя, у которого Premium закончился.
- Тест `test_chatlists_stats_smoke.py`: бусты без Premium запрещены, с `premium.grant` работают.
- Не запускалось (в песочнице нет `tgcrypto`), только `py_compile`. С реальным клиентом не проверено.

# Фикс: `test_sync_smoke` (17/32 -> 32/32) и транспорт/синхронизация

- `server.py`, контейнеры: ответ-контейнер уходил с `msg_id` и чётным/нечётным `seq_no` последнего вложенного сообщения (клиент отбрасывал его как дубликат). Теперь у контейнера свой `msg_id` и чётный `seq_no`.
- `tl/types.py`, `server.py`: неизвестный конструктор внутри контейнера ронял весь контейнер. Теперь каждое вложенное сообщение декодируется по своей длине, остальные отвечаются, а неизвестному уходит `400 INPUT_CONSTRUCTOR_INVALID_<id>`.
- `server.py`: упавший обработчик отвечал `500` (клиенты повторяют 5xx бесконечно), теперь `400 INTERNAL_SERVER_ERROR`.
- `connection.py`: `TCPIntermediatePadded` объявлял длину без паддинга, а писал с ним (поток рассинхронизировался); `TCPFull` после одного пропущенного `seq_no` ронял все следующие кадры, теперь пишет предупреждение и пересинхронизируется.
- `__main__.py`: `messages.sendMessage` не сохранял `random_id`, повторный запрос (потерянный ответ) публиковал сообщение второй раз. Теперь `random_id` сохраняется, повтор возвращает исходное сообщение (личка: `updateShortSentMessage`, группа/канал: `updateMessageID`).
- `invokeWithoutUpdates` помечает сокет (`Client.no_updates`), `push_to_users` его пропускает.
- Тесты: `test_sync_smoke.py` теперь логинит пользователя для проверок обёрток (раньше ответ был `AUTH_KEY_UNREGISTERED`), `invokeWithTakeout` берёт настоящий takeout id, `invokeWithBusinessConnection` ждёт `CONNECTION_ID_INVALID`, `future_salts` приходит без обёртки `rpc_result`. `test_messages_ext_smoke.py`: разворачивает `vector` в ответе (74/74).
- Проверено на заглушках `tgcrypto`/`uvloop`/`loguru` (в песочнице их нет), с реальным клиентом не проверялось.

# Фикс: теги участников (member tags) работали только у админов (слой 223)

Причина: в схеме проекта (слой 222) у обычных участников не было поля `rank`: `chatParticipant`, `chatParticipantCreator`, `chatParticipantAdmin`, `channelParticipant`, `channelParticipantSelf`. Тег записывался в БД (`chat_participants.rank`), но клиенту отдавался только в `channelParticipantAdmin/Creator`. Поэтому тег был виден, только если человека сделать админом. Для супергруппы при смене тега обычному участнику вообще не уходило обновление.
- `tools/resources/api.tl` и `velkryn/tl/generated/api_tl.py`: добавлены конструкторы слоя 223 с `rank` (`chatParticipant#38e79fde`, `chatParticipantCreator#e1f867b8`, `chatParticipantAdmin#360d5d2`, `channelParticipant#1bd54456`, `channelParticipantSelf#a9478a1a`). Старые id оставлены для разбора, кодируется новыми (как для `channels.editAdmin`).
- `__main__.py`: `to_tl_chat_participants` и `to_tl_channel_participant` отдают `rank` всем участникам; `messages.editChatParticipantRank` в супергруппе всегда шлёт `updateChannelParticipant` (раньше только для админов).
- Проверено: кодирование/декодирование всех пяти конструкторов с тегом и без. Smoke-тесты не запускались (в песочнице нет `tgcrypto`). С реальным клиентом не проверено.
- Не сделано: `message.from_rank` (подпись тега в самих сообщениях супергруппы) появился только в слое 224+, схема проекта его не знает.

# Фикс: после первой истории в канале переставали уходить сообщения; история висела на "uploading" (схема слоя 223)

Причина: у `user.stories_max_id` и `channel.stories_max_id` в слое 223 тип `RecentStory` (`recentStory flags:# live:flags.0?true max_id:flags.1?int`), а в схеме проекта стоял `int`. Идентификаторы конструкторов `user#31774388` и `channel#1c32b11c` уже были от слоя 223, поэтому клиент читал `RecentStory`, а сервер писал голое число: разбор сдвигался. Поле пишется только когда у канала/пользователя есть активная история, поэтому ломалось именно после первой истории в канале: ответ `sendStory`, пуши и любой ответ с объектом этого канала (в том числе `sendMessage`) клиент разобрать не мог.
- `tools/resources/api.tl` и `velkryn/tl/generated/api_tl.py`: `stories_max_id` у `user` (flags2.5) и `channel` (flags2.4) теперь `RecentStory`.
- `__main__.py`: значение отдаётся как `recentStory(max_id=...)`, а не число.
- Тест `test_live_push_smoke.py` проверяет `stories_max_id.max_id`.
- Историям, уже созданным в канале, ничего делать не нужно (в БД схема не менялась).

# Фикс (ошибочный, к вашей проблеме не относился): импорт истории переписки

Не про сторис: после `messages.startHistoryImport` клиентам теперь уходит прогресс импорта 100% (`sendMessageHistoryImportAction`), а сообщения доставляются и самому импортёру. Оставлено как есть, тесты проходят (`test_messages_extra_smoke` 117/117).

# Фикс: импорт истории в канал вечно висел на "Uploading..." (`messages.startHistoryImport`)

Сервер всё сохранял и отвечал `true`, но клиент не получал сигнала о завершении.
- Клиент считает импорт идущим, пока не увидит прогресс 100% (`sendMessageHistoryImportAction`, приходит как "typing"-апдейт). Сервер его не слал вообще. Теперь после импорта всем сессиям импортирующего уходит `updateShort` с `progress=100`: `updateChannelUserTyping` (канал/супергруппа), `updateChatUserTyping` (группа), `updateUserTyping` (личка). Другим участникам он не уходит.
- Подключение, которое вызвало `startHistoryImport`, получало в ответ только `true`, а импортированные сообщения ему не доставлялись (`_sync` шлёт всем остальным, а результат выбрасывался). Теперь они отправляются и ему.
- Тесты: `test_messages_extra_smoke.py` 117/117 (+9: канал-вещатель, доставка участнику и самому импортёру, прогресс 100, личка). Не проверено с реальным клиентом.

# Фикс: истории канала (`stories.sendStory` -> `PEER_ID_INVALID`)

Раньше `stories.sendStory` принимал только `inputPeerSelf`, а для канала отвечал `PEER_ID_INVALID` (при том что `canSendStory` и `getChatsToSend` канал предлагали). Теперь истории каналов-вещателей работают.
- Хранение: в той же таблице `stories`, ключ `peer_id = -channel_id` (не пересекается с id пользователей), схема не менялась по смыслу. С `stories.peer_id` и `story_albums.peer_id` убран `REFERENCES users(id)`; для уже существующих БД эти две таблицы один раз пересобираются без FK (данные сохраняются): при старте (`init_db`) и лениво перед первой записью истории, чтобы работало и при горячей перезагрузке без рестарта сервера.
- Права: публиковать/менять/удалять/закреплять/смотреть архив может создатель или админ с правом `post_stories` (иначе `CHAT_ADMIN_REQUIRED`); `canSendStory` проверяет то же самое. Смотреть и читать истории канала может любой участник.
- Методы с поддержкой канала: `sendStory`, `editStory`, `deleteStories`, `togglePinned`, `togglePinnedToTop`, `getPinnedStories`, `getStoriesArchive`, `getStoriesByID`, `getPeerStories`, `readStories`, `incrementStoryViews`, `getAllStories` (только для участников канала), `canSendStory`. `updateStory` уходит с `peerChannel` всем участникам, админам - в «owner»-виде.
- Объекты `channel`/`channelFull`: `stories_unavailable=false`, `stories_max_id`, `stories_pinned_available`, `stories` (кольцо вокруг аватара канала).
- Тесты: `test_stories_smoke.py` 64/64 (+24 для каналов: права, доставка, архив, getAllStories для не-участника, channelFull, редактирование/удаление). Соседние `test_channels_smoke`, `test_messages_extra_smoke`, `test_payments_*_smoke` проходят.
- Не сделано для каналов: альбомы, `getStoryViewsList`, реакции, `exportStoryLink`, `togglePeerStoriesHidden` (отвечают `PEER_ID_INVALID`). Не проверено с реальным клиентом.

# Фикс: ошибки из errors.txt

- `payments.getSavedStarGifts` (`methods/payments/payments_ext.py`): `chat_notifications_enabled` отдавался как TL-объект `boolTrue/boolFalse`, а схема ждёт флаг `FlagsOf(bool)`, из-за чего падало `TypeError: Wrong parameter type for 'chat_notifications_enabled'` при кодировании ответа. Теперь передаётся обычный `bool`.
- Импорт истории (`methods/messages/messages_extra.py`): `import_peer` отклонял каналы-вещатели (`broadcast`) с `PEER_ID_INVALID`. Ограничение убрано, в канал можно импортировать историю (нужны права админа/создателя, сообщения уходят как `updateNewChannelMessage`). Не проверено с реальным клиентом, smoke-тесты в песочнице не запускались (нет `tgcrypto`).

# Видео в групповых звонках, часть 2: transport-wide-cc (`sfu.py`)

В 1:1-звонках сервер видео не трогает (клиенты оценивают канал друг с другом), поэтому оттуда брать нечего. В групповом звонке эту роль играет SFU, а у него не было обратной связи, на которой работает оценка пропускной способности отправителя в tgcalls/WebRTC.
- В ответе на join согласованы расширение RTP `transport-wide-cc` (id 3) и `rtcp-fb transport-cc` для аудио и видео.
- SFU запоминает время прихода каждого пакета с transport-wide seq и каждые 100 мс шлёт отправителю RTCP-фидбэк (RTPFB fmt 15: статусы, дельты по 250 мкс, счётчик пакетов фидбэка). Потеря пакета видна отправителю как "не получен".
- REMB и NACK из предыдущего фикса остаются.
- Тесты: `test_sfu_smoke.py` 34/34 (+6: согласование, база/число пакетов/потеря, дельты, длина RTCP, следующий пакет начинается после отчитанного диапазона).
- Не сделано: SCTP data channel tgcalls (ограничения качества `SenderVideoConstraints` / `ReceiverVideoConstraints`) и выбор симулткаст-слоя на сервере. Не проверено с реальным клиентом.

# Фикс: видео в групповых звонках лагало и было ~160p (`sfu.py`)

- В ответе на join параметры rtcp-feedback были в неверном формате (`"ccm fir"`, `"nack pli"` одной строкой), tgcalls ждёт `type` + `subtype`: NACK / PLI / FIR, скорее всего, не включались. Теперь `goog-remb`, `ccm`+`fir`, `nack`, `nack`+`pli`.
- Раз в секунду каждому отправителю видео уходит RTCP REMB (`VELKRYN_GROUPCALL_VIDEO_BITRATE`, по умолчанию 2 500 000 бит/с). Без обратной связи WebRTC-отправитель остаётся на стартовом битрейте, это и давало мыло.
- Ретрансляция потерь: NACK получателя обслуживается из кэша пакетов отправителя (768 пакетов на SSRC), дырки в аплинке отправителя запрашиваются у него NACK-ом (он отвечает по RTX, RTX пересылается как обычный SSRC).
- Запрос ключевого кадра у нового получателя теперь только по медиа-SSRC (RTX-SSRC исключены).
- Тесты: `test_sfu_smoke.py` 28/28 (+5: REMB, формат rtcp-fb, NACK из кэша, NACK по дыре, отсутствие повторов). Не проверено с реальным клиентом.

# Фикс: видео в групповых и конференц-звонках не доходило до других участников

Причина: tgcalls кладёт SSRC камеры в join-параметры всегда, а `video_stopped` лишь говорит, что камера сейчас выключена; включается она потом через `phone.editGroupCallParticipant(video_stopped=false)`. Сервер при `video_stopped` на join выбрасывал описание видео, а при включении камеры отвечал `GROUPCALL_NOT_MODIFIED`, поэтому другие участники никогда не получали `groupCallParticipant.video`.
- `groupcalls.py`: описание видео хранится всегда, при выключенной камере помечено `inactive` (другим не показывается). `video_stopped=false` активирует его (только владелец, учитывается `can_start_video`, `video_joined=1`), `video_stopped=true` снова скрывает, SSRC сохраняются.
- `sfu.py` / `groupcalls.py`: `ssrc-groups` читаются и из корня join-параметров, и из вложенного объекта `video`; `endpoint` тоже.
- Тесты: `test_groupcalls_smoke.py` (+9 проверок). Проверено без реального клиента Telegram.

# Рефакторинг: реализации методов вынесены в `velkryn/methods/<namespace>/`

Модули, в которых реализованы RPC-методы, перенесены из корня пакета в `velkryn/methods/` и разложены по пространствам имён TL. Код модулей не менялся, только импорты (`from velkryn import messages_ext as mx` -> `from velkryn.methods.messages import messages_ext as mx`).
- `messages/`: messages_ext, messages_extra, messages_final, messages_more, reactions, polls, discussion, monoforum, secret_chats, stickers
- `account/`: account_biz, account_ext, chat_settings; `payments/`: payments, payments_ext, payments_final; `phone/`: calls, groupcalls
- `auth/auth.py`, `bots/bots.py`, `channels/channels.py`, `chatlists/chatlists.py`, `contacts/contacts.py`, `help/help_ext.py`, `upload/upload_api.py`, `users/profile.py`, `stats/stats_boosts.py`, `core/core_api.py` (msgs_ack, invokeWithLayer и т.п.)
- В корне остались слой данных и инфраструктура: `db.py`, `*_db.py`, `server.py`, `connection.py`, `premium.py`, `sfu.py`, `turn.py`, `proxy.py`, `__main__.py`.
- Горячая перезагрузка теперь следит за `velkryn/**/*.py`. Обновлены импорты в `__main__.py`, `db.py`, `server.py`, `auth_db.py`, `sticker_db.py`, `tools/` и тестах.

# Premium: платные функции включаются вместе с подпиской

Лимиты `premium.LIMITS` (обычный / Premium) отдаются клиенту через `help.getAppConfig` (`*_limit_default` / `*_limit_premium`, флаги `premium`, `premium_purchase_blocked`) и `help.getConfig` (`caption_length_max`), и проверяются сервером; после покупки/окончания подписки меняются сразу.
- Закреплённые диалоги 5 / 10 (`messages.toggleDialogPin` раньше не ограничивал вообще, теперь `PINNED_DIALOGS_TOO_MUCH`), папки 10 / 20, избранные стикеры 5 / 10, сохранённые GIF 100 / 200, "о себе" 70 / 140 (`ABOUT_TOO_LONG`), подпись к медиа 1024 / 2048, загрузка файла 4000 / 8000 частей (2 / 4 ГБ), реакций на сообщение 1 / 3.
- Только Premium (`PREMIUM_ACCOUNT_REQUIRED`): эмодзи-статус (`account.updateEmojiStatus`), цвет профиля и фоновое эмодзи (`account.updateColor`), кастомные и премиум-реакции (`messages.sendReaction`).
- Тесты: `test_payments_final_smoke.py` (67), в `test_account_smoke.py` / `test_chat_settings_smoke.py` аккаунту перед этими вызовами выдаётся Premium. Падения `test_auth_smoke`, `test_sync_smoke`, `test_messages_ext_smoke` были и в исходном архиве.

# Premium (новый модуль `velkryn/premium.py`)

Тест: `tools/tests/test_payments_final_smoke.py`. Подписка хранится в `premium_subs(user_id, until)`; денег нет, поэтому кнопка **Subscribe** в настройках просто выдаёт Premium.
- `assignAppStoreTransaction` / `assignPlayMarketTransaction` с `inputStorePaymentPremiumSubscription` продлевают подписку (1/6/12 мес. по product id в чеке, иначе 1 мес.; чек не проверяется), `inputStorePaymentGiftPremium` дарит Premium другому пользователю. Ответ - `updates` со свежим `user` (`premium=true`), остальные сессии получают `updateUser`. Прочие purpose -> `PURPOSE_INVALID`.
- `payments.applyGiftCode` теперь выдаёт Premium на `days` дней кода.
- Флаг `premium` во всех `user`, `help.getPremiumPromo` (реальный статус, тарифы 1/6/12 мес., `current`), `users.getRequirementsToContact` (Premium-отправитель проходит ограничение "только контакты и Premium").
- Оператор: `premium.grant(user_id, days)`, `premium.revoke(user_id)`, `premium.is_premium(user_id)`.

# payments.*: последние 23 метода (новый модуль `velkryn/methods/payments/payments_final.py`) - теперь реализованы все методы `payments.*`

Тест: `tools/tests/test_payments_final_smoke.py` (43 проверки). Итого по схеме 757 из 757 методов. Платить можно только Stars (XTR); карты/Apple Pay/Google Pay недоступны (`PAYMENT_PROVIDER_INVALID`).
- **Инвойсы и формы**: `exportInvoice` (только бот, XTR -> `https://t.me/$slug`), `getPaymentForm` (`inputInvoiceSlug`), `validateRequestedInfo`, `sendStarsForm` / `sendPaymentForm` (реально списывают Stars у пользователя и зачисляют боту через ledger; `BALANCE_TOO_LOW`, `FORM_ID_INVALID`, `FORM_ALREADY_PAID`), `getPaymentReceipt` (счетов-сообщений нет -> `MESSAGE_ID_INVALID`).
- **Гифт-коды**: `checkGiftCode`, `applyGiftCode`; коды создаёт оператор `payments_final.create_gift_code(days, from_id)`; `GIFT_SLUG_INVALID` / `GIFT_SLUG_EXPIRED`. Premium не выдаётся (в проекте нет флага).
- **Розыгрыши**: `getGiveawayInfo` -> `MESSAGE_ID_INVALID`, `launchPrepaidGiveaway` -> `GIVEAWAY_ID_INVALID` (розыгрышей нет).
- **Подарки**: `transferStarGift` (уникальные, владелец меняется), `updateStarGiftPrice` (уникальные, 125+ Stars или 0), `getUniqueStarGiftValueInfo`, `getCraftStarGifts` (пусто); `upgradeStarGift`, `craftStarGift`, `getStarGiftUpgradePreview/Attributes`, `getStarGiftWithdrawalUrl`, `sendStarGiftOffer`, `resolveStarGiftOffer` проверяют аргументы и отвечают ошибкой `*_UNAVAILABLE` / `STARGIFT_INVALID` (каталога атрибутов, офферов, TON нет).
- **Аукционы**: `getStarGiftAuctionState` -> `STARGIFT_AUCTION_INVALID`, `getStarGiftAuctionAcquiredGifts` -> пусто.
- Таблицы: `payment_invoices`, `payment_forms`, `gift_codes`. Коды ошибок вне документации выбраны сервером.

# payments.*: ещё 25 методов (новый модуль `velkryn/methods/payments/payments_ext.py`)

Тест: `tools/tests/test_payments_ext_smoke.py` (89 проверок). Итого по схеме реализовано 734 из 757 методов; не хватает 23 в `payments.*` (платёжные формы/инвойсы, розыгрыши и gift-коды, отправка/апгрейд/передача/перепродажа подарков, аукционы, офферы, крафт).
- **Сохранённые подарки**: `getSavedStarGifts` (пагинация, фильтры exclude_*, `collection_id`, sort_by_value; чужие аккаунты видят только открытые), `getSavedStarGift` (по msg_id / saved_id / slug), `saveStarGift` (скрыть/показать), `convertStarGift` (подарок -> Stars в ledger), `toggleStarGiftsPinnedToTop` (до 6, `PINNED_TOO_MUCH`), `toggleChatStarGiftNotifications` (канал, нужен админ), `getUniqueStarGift`, `getResaleStarGifts`, `checkCanSendGift` (каталог пуст -> `STARGIFT_INVALID`), `getStarGiftActiveAuctions` (пусто). Подарки кладёт `payments_ext.grant_saved_gift(owner_id, gift_dict, ...)` - сами по себе они не появляются (каталога подарков нет).
- **Коллекции подарков**: `getStarGiftCollections` (hash / NotModified), `createStarGiftCollection`, `updateStarGiftCollection` (название, add/delete/order), `reorderStarGiftCollections`, `deleteStarGiftCollection`; до 15 коллекций, название 1-12 символов, до 1000 подарков.
- **Star-ref**: `connectStarRefBot` (нужна активная программа, `https://t.me/<bot>?start=<slug>`, повтор возвращает ту же ссылку), `editConnectedStarRefBot` (revoke). `getConnectedStarRefBot(s)` теперь читают реальные подключения (пагинация offset_date/offset_link). Начисления рефералам не делаются.
- **Подписки на Stars**: `changeStarsSubscription` (отмена/возобновление до конца периода), `fulfillStarsSubscription` (продлить сейчас, списывает через ledger), `botCancelStarsSubscription`; `getStarsSubscriptions` показывает настоящие подписки (`subscriptions_missing_balance`). Создаёт подписку `payments_ext.create_subscription(user_id, bot_id, stars, period, title)` (будущая платёжная форма).
- **Доход**: `getStarsRevenueStats` по ledger (графики за 30 дней и по часам, overall/current, `usd_rate`); вывод отключён -> `getStarsRevenueWithdrawalUrl` = `STARS_WITHDRAWAL_UNAVAILABLE`, `getStarsRevenueAdsAccountUrl` = `ADS_ACCOUNT_UNAVAILABLE`.
- **Покупки в сторах**: `assignAppStoreTransaction`, `assignPlayMarketTransaction` проверяют purpose/чек, но чеки Apple/Google проверить нечем -> `PURCHASE_VERIFICATION_UNAVAILABLE`.
- Таблицы: `saved_gifts`, `gift_collections`, `gift_collection_items`, `gift_chat_notify`, `starref_connections`, `stars_subscriptions` (создаются в `payments.init_tables`). Коды ошибок, которых нет в документации Telegram (`STARREF_PROGRAM_MISSING`, `STARGIFT_CONVERT_UNAVAILABLE` и т.п.), выбраны сервером.

# payments.*: 16 методов + ledger звёзд (новый модуль `velkryn/methods/payments/payments.py`)

Тест: `tools/tests/test_payments_smoke.py` (49 проверок). Итого по схеме реализовано 709 из 757 методов; не хватает только 48 в `payments.*` (платёжные формы, подарки, подписки, розыгрыши, статистика доходов).
- Ledger: таблицы `stars_balance`/`stars_tx`; `payments.credit_stars(user_id, n)` (пополнение оператором), `payments.record_charge(user_id, bot_id, stars, title, ...)` (пользователь платит боту; будущая платёжная форма должна звать её). `payments.getStarsStatus` теперь показывает настоящий баланс.
- Баланс и история: `getStarsTransactions` (inbound/outbound/ascending, постраничность `offset`/`next_offset`; свой аккаунт или бот, которым вы владеете), `getStarsTransactionsByID`, `getStarsSubscriptions` (подписок нет).
- `refundStarsCharge` (только бот): возврат своего платежа пользователю, `CHARGE_ID_INVALID`, `CHARGE_ALREADY_REFUNDED`, `USER_ID_INVALID`.
- Опции: `getStarsTopupOptions`, `getStarsGiftOptions`, `getStarsGiveawayOptions` (пусто), `getPremiumGiftCodeOptions` (3/6/12 мес.), `canPurchaseStore`, `getStarGifts` (каталог пуст). Цены условные (USD, ~1.99 цента за звезду).
- `getSavedInfo`/`clearSavedInfo` (хранилище `payment_saved_info`; наполнять его будет платёжная форма), `getBankCardData` (проверка Луна + название платёжной системы, без банка).
- Star-ref: `getSuggestedStarRefBots` (боты с активной программой из `bots.updateStarRefProgram`, по комиссии или дате), `getConnectedStarRefBots`/`getConnectedStarRefBot` (подключение не реализовано - всегда пусто).
- Настоящих денег нет: звёзды появляются только через `credit_stars`.

# bots.*: реализованы все 30 методов (новый модуль `velkryn/methods/bots/bots.py`)

Тест: `tools/tests/test_bots_smoke.py` (177 проверок; запуск `DISABLE_HR=1 python3 tools/tests/test_bots_smoke.py`). Таблицы создаются сами (`db.init_db`), в том числе в существующей БД.
Раньше в проекте не было ни одного метода `bots.*`.

## Кто что может вызывать
BotFather в проекте нет, поэтому у бота есть владелец (таблица `bot_owners`): `adb.create_bot(name, username, owner_id=...)`, `bots.set_bot_owner(...)` или `python3 tools/auth_admin.py create-bot Имя username --owner @user` / `set-bot-owner`.
- **Только бот** (иначе `USER_BOT_REQUIRED`): `setBotCommands`, `resetBotCommands`, `getBotCommands`, `setBotMenuButton`, `getBotMenuButton`, `setBotBroadcastDefaultAdminRights`, `setBotGroupDefaultAdminRights`, `sendCustomRequest`, `answerWebhookJSONQuery`, `updateUserEmojiStatus`.
- **Бот или его владелец** (бот не передаёт `bot` или передаёт себя; владелец передаёт бота; иначе `BOT_INVALID`): `setBotInfo`, `getBotInfo`, `toggleUsername`, `reorderUsernames`, `addPreviewMedia`, `editPreviewMedia`, `deletePreviewMedia`, `reorderPreviewMedias`, `getPreviewInfo`, `updateStarRefProgram`, `setCustomVerification`.
- **Только пользователь** (боту - `USER_BOT_INVALID`): `canSendMessage`, `allowSendMessage`, `invokeWebViewCustomMethod`, `toggleUserEmojiStatusPermission`, `getAdminedBots`.
- **Любой**: `getPreviewMedias`, `getPopularAppBots`, `getBotRecommendations`, `checkDownloadFileParams`.

## Команды и кнопка меню
- Области: default / users / chats / chatAdmins / peer / peerAdmins / peerUser, отдельно по языку (`""` или две буквы). Приоритет как в Telegram: peer+user > peerAdmins > peer > chatAdmins > chats|users > default. До 100 команд (`COMMANDS_TOO_MUCH`), имя `[a-z0-9_]{1,32}` (`BOT_COMMAND_INVALID`), описание 1-256 (`BOT_COMMAND_DESCRIPTION_INVALID`), `LANG_CODE_INVALID`. Пустой список = сброс.
- Команды видны в `userFull.bot_info.commands` (по зрителю) и в `chatFull/channelFull.bot_info` для ботов-участников (админ и обычный участник могут видеть разные списки). При изменении боту-собеседникам уходит `updateBotCommands`.
- `setBotMenuButton`/`getBotMenuButton`: кнопка по умолчанию (`inputUserEmpty`) и персональная для пользователя (при `botMenuButtonDefault` персональная убирается); только https-ссылки; `updateBotMenuButton`; отдаётся в `userFull.bot_info.menu_button`.

## Профиль, юзернеймы, права
- `setBotInfo`/`getBotInfo`: для языка `""` имя и «о себе» - это сам аккаунт бота (`first_name`/`about`), описание хранится отдельно; для других языков все три поля хранятся по языку. Лимиты: имя 64, about 120, описание 512 (`FIRSTNAME_INVALID`, `ABOUT_TOO_LONG`, `DESCRIPTION_TOO_LONG`). Изменение профиля уходит всем, кто знает бота, как `updateUser`.
- Юзернеймы: основной (редактируемый) + дополнительные («коллекционные») - добавляются `bots.add_bot_username(bot_id, name, active)` или `auth_admin.py add-bot-username`. Показываются в `user.usernames`, активные находятся через `contacts.resolveUsername`. `toggleUsername`/`reorderUsernames` как в `account.*`: основной выключить нельзя, порядок - ровно набор активных.
- `setBotGroupDefaultAdminRights`/`setBotBroadcastDefaultAdminRights` - в `userFull.bot_group_admin_rights` / `bot_broadcast_admin_rights`.

## Превью магазина (mini apps)
`addPreviewMedia`/`editPreviewMedia`/`deletePreviewMedia`/`reorderPreviewMedias`/`getPreviewInfo`/`getPreviewMedias`: только фото и видео, до 12 на язык (`PREVIEWS_TOO_MUCH`), `MEDIA_INVALID` / `MEDIA_NEW_INVALID`; существующий элемент задаётся как `inputMediaPhoto/inputMediaDocument`. `botInfo.has_preview_medias`.

## Отправка сообщений, веб-вью, mini apps
- `canSendMessage`: true, если пользователь писал боту, нажал Start, разрешил запись в mini app / меню вложений или вызвал `allowSendMessage`; заблокированный бот - false. `allowSendMessage` создаёт служебное сообщение `messageActionBotAllowed(from_request)` один раз.
- `sendCustomRequest` / `invokeWebViewCustomMethod`: сначала серверные методы (`bots.register_custom_method(name, fn)`, async поддерживается; встроенный `velkryn.ping`), для остальных `invokeWebViewCustomMethod` отправляет запрос самому боту как `updateBotWebhookJSONQuery`, бот отвечает `answerWebhookJSONQuery` (таймаут `VELKRYN_BOT_TIMEOUT`, иначе `BOT_RESPONSE_TIMEOUT`; `DATA_JSON_INVALID`, `QUERY_ID_INVALID`). Другим частям сервера доступна корутина `bots.request_webhook_json(bot_id, data)`.
- `getPopularAppBots`: боты с mini app (`web_apps` / `bot_apps`), по числу пользователей, которые ими пользовались; постраничность `offset`/`next_offset`. В `user` появился `bot_has_main_app`.
- `checkDownloadFileParams`: `true`, если файл https, имя без путей, а хост - хост mini app бота (или поддомен) либо из `VELKRYN_BOT_DOWNLOAD_HOSTS` (`*` - любой); иначе `false`.

## Эмодзи-статус, рефералки, верификация, рекомендации
- `toggleUserEmojiStatusPermission` (пользователь разрешает) + `updateUserEmojiStatus` (бот ставит; `USER_PERMISSION_DENIED` без разрешения, `EMOJI_STATUS_INVALID` для прошедшего `until` и коллекционных статусов). `updateUserEmojiStatus` + `updateUser` уходят пользователю; `userFull.bot_can_manage_emoji_status`.
- `getAdminedBots`: боты, где вы владелец.
- `updateStarRefProgram`: комиссия 0 или 1-900 промилле (`STARREF_PERMILLE_INVALID`), срок 1-36 мес. (`STARREF_EXPIRE_INVALID`); комиссия 0 завершает программу через 24 часа (до этого новая программа - `STARREF_AWAITING_END`). Программа отдаётся в `userFull.starref_program`. Звёзды не начисляются (`payments.*` в проекте нет).
- `setCustomVerification`: бот становится верификатором через `bots.set_bot_verifier(bot_id, icon_doc_id, company, can_modify_custom_description, custom_description)` / `auth_admin.py set-bot-verifier`; иначе `USER_PERMISSION_DENIED`. Работает для пользователей, групп и каналов: `userFull.bot_verification`, `user.bot_verification_icon`, `channel.bot_verification_icon`, `channelFull.bot_verification`, `botInfo.verifier_settings`.
- `getBotRecommendations`: другие боты, которыми пользуются те же люди (по числу общих пользователей, до 20).

## Изменения в старом коде
`db.py` (создание таблиц), `__main__.py` (регистрация + хуки в `getFullUser`, `to_tl_channel`, `channelFull`, `chatFull`), `account_ext.py` (`user_fields` берёт поля бота, чистка таблиц при удалении аккаунта), `contacts.py` (`resolveUsername` по дополнительному юзернейму бота), `messages_final.py` (флаг `from_request` у `messageActionBotAllowed`), `auth_db.create_bot(..., owner_id=None)`, `tools/auth_admin.py` (команды `--owner`, `set-bot-owner`, `add-bot-username`, `set-bot-verifier`).

## Не сделано / допущения
- Язык клиента сервер не знает, поэтому `userFull`/`chatFull` отдают команды и описание языка по умолчанию (`""`); другие языки доступны через `getBotCommands`/`getBotInfo`.
- `updateBotCommands` рассылается для областей default/users/peer/peerAdmins/peerUser; для chats/chatAdmins клиенты увидят изменения при следующем `getFull*`.
- Не поддерживаются `botInfo.description_photo/description_document`, `app_settings`, `user.bot_active_users`, `starRefProgram.daily_revenue_per_user`.
- Коды ошибок в крайних случаях (`BOT_COMMAND_SCOPE_INVALID`, `METHOD_INVALID`, `PREVIEWS_TOO_MUCH`, `MEDIA_NEW_INVALID`, `DESCRIPTION_TOO_LONG`, `USER_PERMISSION_DENIED` для не-верификатора) выбраны по аналогии с остальным API, с реальным сервером Telegram не сверялись.

# Групповые и конференц-звонки: исправлено зависание на «Connecting...»

Причины (сверено с исходниками tgcalls, `GroupNetworkManager.cpp`, `GroupJoinPayloadInternal.cpp`) - `velkryn/sfu.py`:
1. **Ответ на join не разбирался клиентом.** `generation` и `component` кандидата отдавались числами, а tgcalls читает все поля кандидата только как строки; одно нестроковое поле - и весь `updateGroupCallConnection` отбрасывается. Теперь все поля строки.
2. **Не совпадал SRTP-набор.** tgcalls выключает `SRTP_AES128_CM_SHA1_80` и принимает только GCM, а SFU предлагал только его - DTLS-рукопожатие не заканчивалось. Добавлен `SRTP_AEAD_AES_128_GCM` (RFC 7714, RTP и RTCP; сверено побайтно с libsrtp2), SHA1_80 оставлен запасным. Профиль берётся из результата DTLS.
3. **Нет номинации ICE.** Клиент всегда `ICE-CONTROLLED` и считает сервер полным агентом, поэтому ждёт `USE-CANDIDATE`. SFU теперь сам шлёт проверку с `ICE-CONTROLLING` + `USE-CANDIDATE` (пароль клиента берётся из join-параметров) и стартует DTLS после подтверждения, а не раньше (ClientHello до готовности ICE клиент выбрасывает).
4. Адрес сессии больше не «прыгает» между сетями телефона после подтверждения пары.

Тест: `python3 tools/tests/test_sfu_smoke.py` (23 проверки). Не сделано: SCTP data channel клиента (ограничения качества видео), transport-cc.
Важно для работы вживую: `VELKRYN_PUBLIC_IP` = реальный внешний адрес сервера (не 127.0.0.1) и открытый UDP-порт `VELKRYN_GROUPCALL_UDP_PORT` (по умолчанию 4441).

# messages.*: оставшиеся 27 методов - теперь реализованы все 240

Новые модули: `velkryn/methods/messages/secret_chats.py` (секретные чаты), `velkryn/methods/messages/messages_final.py` (остальное).
Тесты: `tools/tests/test_secret_chats_smoke.py` (78 проверок), `tools/tests/test_messages_final_smoke.py` (171 проверка).
Запуск: `DISABLE_HR=1 python3 tools/tests/test_messages_final_smoke.py`. Таблицы создаются сами (`db.init_db`).

## Секретные чаты (10)
`requestEncryption`, `acceptEncryption`, `discardEncryption`, `setEncryptedTyping`, `readEncryptedHistory`, `sendEncrypted`, `sendEncryptedFile`, `sendEncryptedService`, `receivedQueue`, `reportEncryptedSpam`.
- Сервер хранит только половины DH (`g_a`/`g_b`), отпечаток ключа и непрозрачные blob-ы. Проверка `g_a`/`g_b` как в Telegram (`DH_G_A_INVALID` / `G_B_INVALID`), повтор `requestEncryption` с тем же `random_id` возвращает тот же чат, повтор отправки с тем же `random_id` не дублирует.
- Очередь на получателя с отдельным qts на пользователя (не ниже общего счётчика `global_qts`); `receivedQueue` подтверждает и удаляет содержимое. До 256 КБ на сообщение (`DATA_INVALID`).
- `updates.getState` / `updates.getDifference` теперь отдают qts пользователя, `new_encrypted_messages` (неподтверждённые) и `updateEncryption` для чатов, изменившихся, пока клиент был офлайн.
- Не сделано: скачивание зашифрованных файлов через `upload.getFile` (файлы хранятся и отдаются как `encryptedFile`), отдельный `access_hash` для каждой стороны.

## Игры (4)
`setGameScore`, `setInlineGameScore`, `getGameHighScores`, `getInlineGameHighScores`.
- Игру заводит `messages_final.register_game(bot_id, short_name, title, description, photo_id, document_id)` (BotFather-а нет). Отправляет её бот: `sendMedia(inputMediaGame)`, либо пользователь через inline-результат `inputBotInlineResultGame`.
- У игры автоматическая кнопка «Play …» (`keyboardButtonGame`), `getBotCallbackAnswer(game=true)` доставляется боту как `updateBotCallbackQuery` с `game_short_name`, бот отвечает `setBotCallbackAnswer(url=...)`.
- Счёт хранится отдельно для каждого чата. `BOT_SCORE_NOT_MODIFIED`, `force`, `edit_message` (таблица результатов в тексте сообщения), служебное сообщение `messageActionGameScore`. `getGameHighScores`: топ-3 и соседи игрока.

## Inline-сообщения и клавиатуры
`editInlineBotMessage`.
- Сообщения, отправленные пользователем через бота (`sendInlineBotResult`, `sendWebViewResultMessage`), запоминаются (`via_bot_id` в сообщении); боту в `updateBotInlineSend` приходит `msg_id` (`InputBotInlineMessageID64`) для сообщений с клавиатурой и игр. Callback-запросы по ним идут боту как `updateInlineBotCallbackQuery`.
- Теперь **хранятся и отдаются inline/reply-клавиатуры** у сообщений ботов (`reply_markup`), `messages.editMessage` бота умеет менять клавиатуру (в том числе без смены текста). Правка без `reply_markup` убирает клавиатуру, как в Telegram.
- Входные кнопки `inputKeyboardButtonUrlAuth/UserProfile/RequestPeer` приводятся к тем, что получают клиенты.

## Платежи ботов (2)
`setBotShippingResults`, `setBotPrecheckoutResults`.
- Методов `payments.*` в проекте нет, поэтому реализован сам обмен: корутины `messages_final.request_shipping(...)` / `request_precheckout(...)` шлют боту `updateBotShippingQuery` / `updateBotPrecheckoutQuery`, ждут ответ (`VELKRYN_BOT_TIMEOUT`) и возвращают его. Будущий платёжный поток должен вызывать их.

## WebView и mini apps (6)
`sendWebViewResultMessage`, `sendWebViewData`, `sendBotRequestedPeer`, `getBotApp`, `requestAppWebView`, `requestMainWebView`.
- `sendWebViewResultMessage`: `bot_query_id` = `AAH<query_id>` из initData; сообщение публикуется от имени пользователя «через бота», пользователю приходит `updateWebViewResultSent`.
- `sendWebViewData`: служебное сообщение в чате с ботом; бот видит `messageActionWebViewDataSentMe` с данными, пользователь - без данных.
- `sendBotRequestedPeer`: проверяется кнопка `keyboardButtonRequestPeer` в сохранённой клавиатуре (`BUTTON_ID_INVALID`), тип выбранных пиров и `max_quantity` (`REQUESTED_PEERS_INVALID`); бот видит `messageActionRequestedPeerSentMe` с деталями.
- Приложения по ссылке t.me/bot/app заводит `messages_final.register_bot_app(...)`; главное mini app - как раньше `messages_extra.register_web_app`. `getBotApp` с `hash` -> `botAppNotModified`, `inactive` до первого запуска; `write_allowed` один раз пишет `messageActionBotAllowed`.

## Todo-списки (2)
`toggleTodoCompleted`, `appendTodoList` + создание через `sendMedia(inputMediaTodo)`.
- Название до 32, пункт до 64 символов, до 30 пунктов; `others_can_append` / `others_can_complete`. Отметки хранятся с автором и датой; снять отметку может тот, кто её поставил, или автор списка. Служебные сообщения `messageActionTodoCompletions` / `TodoAppendTasks`. Список нельзя редактировать через `editMessage`.

## Предложенные посты (1)
`toggleSuggestedPostApproval` + `suggested_post` в `sendMessage`/`sendMedia` в чат «Директ» канала.
- Одобряет админ (`manage_direct_messages`) предложение подписчика, либо пользователь - предложение админа. Одобренный пост публикуется в канале сразу или в `schedule_date` (фоновая задача, период `VELKRYN_MSG_SWEEP_SECONDS`). Служебные сообщения approval / success в ветке чата.
- Звёзды не списываются: цена только сохраняется и показывается (`balance_too_low` всегда false).

## Краткое содержание длинных сообщений (1)
`summarizeText`: встроенное извлекающее краткое изложение (самые информативные предложения в исходном порядке), минимум `VELKRYN_SUMMARY_MIN_CHARS` (400) символов, иначе `INPUT_TEXT_TOO_SHORT`. Заменяется своим движком: `messages_final.SUMMARIZER` или `VELKRYN_SUMMARIZE_CMD`; при `to_lang` и подключённом переводчике краткое изложение переводится.

## Изменения в старом коде
- `__main__.py`: хуки в `resolve_input_media`, `build_message_media_tl`, `row_to_tl_message` (бот видит `*Me`-варианты действий), правки `getState`/`getDifference`, todo/game не редактируются/не уходят в альбомы.
- `messages_extra.py`: игры в inline-результатах (`GAME_INVALID` вместо `RESULT_TYPE_INVALID`), callback по играм и inline-сообщениям, `msg_id` в `updateBotInlineSend`.
- Реплика `updateShortSentMessage` для личных чатов не рендерит сообщение, поэтому для сообщений с клавиатурой/via-bot в личном чате собеседникам дополнительно уходит `updateEditMessage`.

# messages.*: ещё 27 методов (новый модуль `velkryn/methods/messages/messages_extra.py`)

Тест: `tools/tests/test_messages_extra_smoke.py` (107 проверок; запуск `DISABLE_HR=1 python3 tools/tests/test_messages_extra_smoke.py`). Таблицы создаются сами (`db.init_db`).
Из 240 методов `messages.*` не хватало 54, теперь не хватает 27 (секретные чаты, игры, todo-списки, часть WebView/ботов, суммаризация и т.п.).
Заодно в `tools/tests/test_*_smoke.py` исправлен путь `ROOT` (тесты лежат на уровень глубже, чем ожидал код).

## Закреплённые «сохранённые» диалоги
`getPinnedSavedDialogs`, `toggleSavedDialogPin`, `reorderPinnedSavedDialogs` (до 5, `PINNED_DIALOGS_TOO_MUCH`, `updatePinnedSavedDialogs` на другие устройства).
- Сервер не хранит источник пересланного в «Избранное», поэтому реальная история есть только у диалога «Я» (peer = self); остальные закреплённые пиры в списке не показываются.

## Боты
`startBot`, `getBotCallbackAnswer`, `setBotCallbackAnswer`, `getInlineBotResults`, `setInlineBotResults`, `sendInlineBotResult`, `savePreparedInlineMessage`, `getPreparedInlineMessage`.
- `startBot`: сообщение `/start <param>` (в группе `/start@bot <param>`, бот уже должен быть участником); `START_PARAM_INVALID`, `BOT_INVALID`.
- Callback/inline-запросы доставляются боту как `updateBotCallbackQuery` / `updateBotInlineQuery`; клиент ждёт ответа `VELKRYN_BOT_TIMEOUT` секунд (по умолчанию 10), иначе `BOT_RESPONSE_TIMEOUT`. Кэш ответов по `cache_time` (для inline - с учётом `private`).
- Результаты inline: текст, медиа-авто (фото/документ по id), geo, venue, contact, webpage; игры/инвойсы -> `RESULT_TYPE_INVALID`. `sendInlineBotResult` отправляет обычным `sendMessage`/`sendMedia` (расписание, reply_to, silent работают) и шлёт боту `updateBotInlineSend`. Пометки «via @bot» и кнопки (reply_markup) у сообщений не хранятся.
- Prepared inline messages живут час (`expire_date`).

## Mini apps и меню вложений
`getAttachMenuBot`, `toggleBotInAttachMenu`, `requestSimpleWebView`, `requestWebView`, `prolongWebView` (+ `getAttachMenuBots` теперь показывает включённых ботов).
- У бота есть mini app только после `velkryn.methods.messages.messages_extra.register_web_app(bot_id, url, short_name)` (BotFather-а в проекте нет), иначе `BOT_INVALID`.
- `initData` подписывается как у Telegram (HMAC-SHA256, ключ из токена бота), URL собирается с `#tgWebAppData=...&tgWebAppVersion&tgWebAppPlatform`. Только https (`URL_INVALID`).

## Расшифровка и перевод
`transcribeAudio`, `rateTranscribedAudio`, `translateText`.
- Движков внутри нет: подключаются через `messages_extra.TRANSCRIBER` / `TRANSLATOR` (функции) или команды `VELKRYN_TRANSCRIBE_CMD` (аудио в stdin, текст в stdout) и `VELKRYN_TRANSLATE_CMD` (текст в stdin, язык в `VELKRYN_TO_LANG`). Без движка: `500 TRANSCRIPTION_UNAVAILABLE` / `500 TRANSLATION_UNAVAILABLE`.
- Расшифровка кэшируется по сообщению, оценки сохраняются. Перевод: до 20 текстов по 4096 символов; `TO_LANG_INVALID`, `INPUT_TEXT_EMPTY`, `INPUT_TEXT_TOO_LONG`. Сущности (форматирование) в переводе не сохраняются.

## Импорт истории
`checkHistoryImport`, `checkHistoryImportPeer`, `initHistoryImport`, `uploadImportedMedia`, `startHistoryImport`.
- Разбирается экспорт в стиле WhatsApp (`12/31/20, 10:15 PM - Имя: текст`, `[31.12.20, 22:15:03] Имя: текст`, многострочные сообщения; порядок день/месяц определяется по файлу; время считается UTC). `pm`/`group` и название группы определяются по заголовку.
- Импорт в личный чат (не с собой/ботом) или в группу/супергруппу, где вы админ. Сообщения публикуются от вашего имени с префиксом `Имя: `, исходная дата сохраняется; медиа привязывается по имени файла из `uploadImportedMedia`. До 20000 сообщений на импорт.

## Прочее
`searchCustomEmoji` (по эмодзи и ключевым словам в наборах custom emoji, `emojiListNotModified` по hash), `reportSponsoredMessage` (жалоба пишется в таблицу, реклама не отдаётся), `getDhConfig` (g=3, 2048-бит простое из `gen_primes`, версия 1).

# messages.*: ещё 35 методов (новый модуль `velkryn/methods/messages/messages_more.py`)

Тест: `tools/test_messages_more_smoke.py` (123 проверки). Таблицы создаются сами (`db.init_db`). Раньше из 240 методов `messages.*` не было 91, теперь не хватает 56 (боты/inline, WebView, секретные чаты, импорт истории, игры, бизнес-шорткаты и т.п.).

## Отложенные сообщения
`getScheduledMessages`, `deleteScheduledMessages`, `sendScheduledMessages`; `getScheduledHistory` теперь настоящий.
- `sendMessage(schedule_date=...)` сохраняет запрос; фоновая задача (каждые `VELKRYN_MSG_SWEEP_SECONDS`, по умолчанию 3 с) отправляет его через обычный `sendMessage`. Ошибки: `SCHEDULE_DATE_INVALID`, `SCHEDULE_DATE_TOO_LATE`, `SCHEDULE_TOO_MUCH` (100 на чат). Только текст; `sendMedia` с `schedule_date` по-прежнему уходит сразу.
- «Когда в сети» (0x7FFFFFFE) отправляется при ближайшей проверке. Отправка не делает пользователя «онлайн». `has_scheduled` заполняется в userFull/chatFull/channelFull.

## Автоудаление
`setHistoryTTL`, `setDefaultHistoryTTL`; `getDefaultHistoryTTL` теперь читает сохранённое значение (раньше всегда 10).
- Сервисное сообщение `messageActionSetMessagesTTL`, `ttl_period` в full-объектах и сообщениях; просроченные сообщения (не сервисные) удаляются фоновой проверкой раз в 15 с с рассылкой `updateDelete*`.
- Значение по умолчанию только хранится, к новым диалогам автоматически не применяется.

## Быстрые ответы (8 методов)
`getQuickReplies`, `checkQuickReplyShortcut`, `editQuickReplyShortcut`, `deleteQuickReplyShortcut`, `reorderQuickReplies`, `getQuickReplyMessages`, `sendQuickReplyMessages`, `deleteQuickReplyMessages`.
- Шаблоны создаются через `sendMessage(quick_reply_shortcut=...)`. Лимиты: 100 шорткатов, 20 сообщений; пустой шорткат удаляется. Premium не проверяется.

## Фактчек
`getFactCheck`, `editFactCheck`, `deleteFactCheck`; `message.factcheck` в истории. Кто может: `VELKRYN_FACTCHECKERS` (id через запятую, `*` — все), иначе админы чата. Страна: `VELKRYN_FACTCHECK_COUNTRY` (по умолчанию `ZZ`).

## Топики форумов
`createForumTopic`, `editForumTopic`, `getForumTopics`, `getForumTopicsByID`, `updatePinnedForumTopic`, `reorderPinnedForumTopics`, `deleteTopicHistory`.
- id топика = id сервисного сообщения; сообщения топика - с `reply_to_top_id`. «General» (id 1) виртуальный. До 5 закреплённых. Счётчики непрочитанного пока 0; закрытый топик не блокирует отправку.

## Прочее
`reportMessagesDelivery`, `togglePeerTranslations` (`translations_disabled`), `toggleDialogFilterTags` (`tags_enabled`), `saveDefaultSendAs` (только свой аккаунт), `getRecentLocations`, `deletePhoneCallHistory` (звонков нет - пусто), `getEmojiGameInfo` (недоступно), `requestUrlAuth`/`acceptUrlAuth` (default), `getSponsoredMessages` (пусто), `viewSponsoredMessage`, `clickSponsoredMessage`.

# account.*: реализованы почти все оставшиеся методы группы

Новый модуль: `velkryn/methods/account/account_ext.py` (хранилище + RPC). Тест: `tools/test_account_smoke.py` (92 проверки).
Таблицы/колонки создаются при старте сами (`db.init_db`), в т.ч. в существующей БД. Раньше из 123 методов `account.*` было 48;
теперь реализованы все 123 (Passport, Business и платные сообщения - в `velkryn/methods/account/account_biz.py`, см. раздел ниже).

## Уведомления
`updateNotifySettings`, `getNotifySettings` (теперь настоящий), `resetNotifySettings`, `getNotifyExceptions`,
`getReactionsNotifySettings` / `setReactionsNotifySettings`, `registerDevice` (хранит токен) / `unregisterDevice`.
- Настройки: по пиру (в т.ч. тема форума), по группам `users` / `chats` / `broadcasts`. Хранятся `show_previews`, `silent`, `mute_until`, звук, настройки историй.
- Изменение уходит `updateNotifySettings` на другие устройства. `peerNotifySettings` теперь настоящие в `getDialogs`/`getPeerDialogs`/
  `getFullUser`/`getFullChat`/`getFullChannel` (раньше везде была константа «не заглушено»).
- Пуш-шлюза нет: токены устройств только хранятся.

## Аккаунт
- `deleteAccount`: с 2FA требует пароль; аккаунт помечается `deleted` (имя/ник/фото/телефон стираются, номер освобождается для новой регистрации),
  все сессии закрываются, знакомым уходит `updateUser`; в `user` приходит `deleted=true`.
- `getAccountTTL` / `setAccountTTL` (1..730 дней, по умолчанию 180; `TTL_DAYS_INVALID`). Автоудаление неактивных аккаунтов НЕ запускается (в БД есть старые аккаунты).
- `sendChangePhoneCode` / `changePhone` (`PHONE_NUMBER_OCCUPIED`, `PHONE_CODE_EXPIRED/INVALID/EMPTY`), код смены - тот же `VELKRYN_LOGIN_CODE`,
  выводится в лог. `sendConfirmPhoneCode`/`confirmPhone`, `sendVerifyPhoneCode`/`verifyPhone`, `sendVerifyEmailCode`/`verifyEmail`.
- `updateDeviceLocked`, `invalidateSignInCodes`, `setContactSignUpNotification` / `getContactSignUpNotification`,
  `setContentSettings` / `getContentSettings` (теперь хранятся; по умолчанию sensitive выключен, как у Telegram), `toggleSponsoredMessages`,
  `setMainProfileTab` (`userFull.main_tab`).

## Пароль, веб-сессии, takeout
- `resetPassword` (ожидание 7 дней, `VELKRYN_PASSWORD_RESET_WAIT`) / `declinePasswordReset`; `account.password.pending_reset_date`.
- `resendPasswordEmail` / `confirmPasswordEmail` / `cancelPasswordEmail`, `getTmpPassword` (нужен 2FA, `TMP_PASSWORD_DISABLED`).
- `getWebAuthorizations` / `resetWebAuthorization` / `resetWebAuthorizations`; `initTakeoutSession` / `finishTakeoutSession`;
  `invokeWithTakeout` теперь принимает выданный takeout id (`TAKEOUT_INVALID` для чужих).

## Профиль и медиа
- `updateEmojiStatus` (с `until`), `getRecentEmojiStatuses` / `clearRecentEmojiStatuses`, `getCollectibleEmojiStatuses`,
  `getChannelDefaultEmojiStatuses`; `user.emoji_status` и `user.usernames` теперь заполняются. Подарочных (collectible) статусов на сервере нет.
- `toggleUsername` / `reorderUsernames` (у аккаунта один редактируемый ник; чужие/лишние -> `USERNAME_INVALID`, повтор -> `USERNAME_NOT_MODIFIED`).
- `getAutoDownloadSettings` (раньше «всё выключено») / `saveAutoDownloadSettings`; `getAutoSaveSettings` / `saveAutoSaveSettings` / `deleteAutoSaveExceptions`.
- `getSavedRingtones` / `saveRingtone` / `uploadRingtone` (mp3/ogg/m4a до 300 КБ; длительность не определяется), `uploadTheme`.
- `reportPeer` / `reportProfilePhoto` (пишутся в таблицу `peer_reports` и лог), `getDefaultGroupPhotoEmojis`, `getDefaultBackgroundEmojis`,
  `getChannelRestrictedStatusEmojis` (пустые списки).

# account.*: Passport, Business и платные сообщения (последние 21 метод)

Новый модуль: `velkryn/methods/account/account_biz.py`. Тест: `tools/test_account_biz_smoke.py` (96 проверок).

## Telegram Passport
`getAllSecureValues`, `getSecureValue`, `saveSecureValue`, `deleteSecureValue`, `getAuthorizationForm`, `acceptAuthorization`.
- Значения хранятся зашифрованными так, как их прислал клиент (сервер ключей не видит); `hash` считает сервер. Файлы (`inputSecureFileUploaded`)
  складываются в `secure_files`, скачиваются через `upload.getFile` + `inputSecureFileLocation` (только владелец); не используемые файлы чистятся.
- Нужен облачный пароль (`PASSWORD_REQUIRED`) и `secure_secret_id`. Телефон/почта в `plain_data` принимаются только после
  `verifyPhone` / `verifyEmail` (или собственный номер): `PHONE_VERIFICATION_NEEDED` / `EMAIL_VERIFICATION_NEEDED`.
- Форма: `scope` в JSON (`{"v":1,"d":[...]}` с `one_of`, `selfie`, `translation`, `native_names`) или старый список через пробел/запятую;
  бот должен быть ботом (`BOT_INVALID`), `PUBLIC_KEY_REQUIRED`, `SCOPE_EMPTY` / `SCOPE_INVALID`.
- `acceptAuthorization` сверяет хэши (`SECURE_VALUE_HASH_INVALID`), обязательные типы (`SECURE_VALUE_EMPTY`) и записывает выдачу в `passport_grants`.
  Боту данные не доставляются (у сервера нет Bot API для этого), `users.setSecureValueErrors` по-прежнему только для ботов и ничего не меняет.

## Business
- Профиль: `updateBusinessWorkHours` (проверка интервалов, `open_now` считается по часовому поясу), `updateBusinessLocation`,
  `updateBusinessIntro` (заголовок до 32, описание до 70 символов, стикер из `media_files`), `updateBusinessGreetingMessage`,
  `updateBusinessAwayMessage` (расписание always / custom / outside work hours). Часы, адрес и интро видят все (`userFull.business_*`),
  приветствие и автоответ - только владелец.
- Боты: `updateConnectedBot` (один бот на аккаунт, получатели/права, боту уходит `updateBotBusinessConnect`), `getConnectedBots`,
  `getBotBusinessConnection` (только бот-владелец соединения), `toggleConnectedBotPaused`, `disablePeerConnectedBot`.
- Ссылки: `createBusinessChatLink` / `editBusinessChatLink` / `deleteBusinessChatLink` / `getBusinessChatLinks` / `resolveBusinessChatLink`
  (`https://t.me/m/<slug>`, до 100 ссылок, просмотры считаются без владельца).
- Приветствие/автоответ и подключённый бот только СОХРАНЯЮТСЯ: быстрых ответов (`shortcut_id`) на сервере нет, ничего не отправляется сам,
  а `invokeWithBusinessConnection` по-прежнему отвечает `CONNECTION_ID_INVALID`.

## Платные сообщения
`getPaidMessagesRevenue` (Stars нет, всегда 0) и `toggleNoPaidMessagesException` (исключения хранятся). Удаление аккаунта (`deleteAccount`)
стирает и все эти данные.

# Реакции и опросы: реализованы все методы `messages.*`

Новые модули: `velkryn/methods/messages/reactions.py`, `velkryn/methods/messages/polls.py`, `tools/reactions_admin.py`. Тест: `tools/test_reactions_polls_smoke.py`
(59 проверок). Таблицы/колонки создаются при старте сами (`db.init_db`).

## Реакции (18 методов)
`sendReaction`, `getMessagesReactions`, `getMessageReactionsList`, `setChatAvailableReactions`, `getAvailableReactions`,
`setDefaultReaction`, `getUnreadReactions`, `readReactions`, `reportReaction`, `getTopReactions`, `getRecentReactions`,
`clearRecentReactions`, `getSavedReactionTags`, `updateSavedReactionTag`, `getDefaultTagReactions`, `sendPaidReaction`,
`togglePaidReactionPrivacy`, `getPaidReactionPrivacy`.
- Реакции хранятся по пользователю; сообщения (`getHistory`, апдейты, поиск) отдают `reactions` с `chosen_order`/`my`/`unread` для каждого зрителя.
- Любое изменение уходит как `updateMessageReactions` всем, кто видит сообщение (и на другие устройства автора).
- В каналах список реакторов скрыт (`can_see_list=false`, `BROADCAST_FORBIDDEN`); в «Избранном» реакции = теги (`reactions_as_tags`).
- Политика чата: `chatReactionsAll/Some/None`, `reactions_limit`, видны в `chatFull`/`channelFull`; события пишутся в журнал (`ChangeAvailableReactions`).
- Непрочитанные реакции: `unread_reactions_count` в диалогах, `getUnreadReactions`/`readReactions`.
- `setDefaultReaction` отдаётся как `config.reactions_default`. Топ реакций считается по использованию (запасной набор - стандартные эмодзи).
- Каталог пикера (`getAvailableReactions`) наполняет оператор: `python3 tools/reactions_admin.py add 👍 "Thumbs Up" --static ... --appear ... `.
  Пока каталог пуст, принимается любой эмодзи, а пикер пустой (у сервера нет встроенных анимаций).
- Платные реакции: Stars на сервере нет, `sendPaidReaction` -> `BALANCE_TOO_LOW` (как `stories.sendReaction`); приватность хранится.

## Опросы
`sendVote`, `getPollResults`, `getPollVotes`; создание через `messages.sendMedia(inputMediaPoll)` (в альбомы нельзя).
- Опрос/квиз: 2-10 ответов, множественный выбор, публичные/анонимные, `close_period`/`close_date`, правильный ответ и пояснение квиза
  (видны после голоса или закрытия), переголосовать в квизе нельзя. В каналах опросы всегда анонимные. Право `send_polls` проверяется.
- Голос -> `updateMessagePoll` всем участникам (персонально: `chosen`/`correct`).
- Остановка опроса: `messages.editMessage` с `inputMediaPoll(closed)`. Других правок `editMessage` в проекте по-прежнему нет
  (остальное -> `MESSAGE_EDIT_UNSUPPORTED`).
- Не реализовано: `updateMessagePollVote` (только для ботов), автозакрытие по таймеру пушем (клиент сам считает по `close_date`).

# Обсуждения (комментарии к постам) и Директ (личные сообщения канала)

Новые модули: `velkryn/methods/messages/discussion.py`, `velkryn/methods/messages/monoforum.py`. Тесты: `tools/test_discussion_smoke.py` (31 проверка),
`tools/test_monoforum_smoke.py` (27 проверок). Новые колонки/таблицы создаются при старте сами (в т.ч. в существующей БД).

## Обсуждения
Причина «this post has been removed from the discussion group»: связка канал↔группа хранилась, но посты в группу не
пересылались, не было `messages.getDiscussionMessage`/`getReplies`, а ответов (reply) не было вообще.
- Пост канала автоматически копируется в группу обсуждения (от имени канала, `fwd_from` + `saved_from_peer`); посты, написанные
  до привязки группы, копируются при первом открытии комментариев.
- `messages.getDiscussionMessage`, `getReplies`, `readDiscussion`; у поста поле `replies` (счётчик комментариев, последние авторы).
- Комментарий = ответ в группе с `reply_to_top_id`. Подписчик канала при первом комментарии молча становится участником группы.
- Новый комментарий -> подписчикам канала уходит обновление поста (живой счётчик). Удаление поста удаляет копию и комментарии.
- Ответы (reply) теперь сохраняются и отдаются везде (личка, группы, каналы); `sendMessage/sendMedia/sendMultiMedia` принимают `reply_to`.
- В результатах отправки в группы/каналы добавлен `updateMessageID` (раньше его не было совсем).

## Директ
Раньше переключатель «Прямые сообщения» только ставил флаг. Теперь создаётся скрытая группа-компаньон (monoforum),
канал получает `linked_monoforum_id`.
- Подписчик пишет в компаньон и видит только свою переписку; админ (владелец или право `manage_direct_messages`) видит все
  диалоги: `messages.getSavedDialogs/getSavedDialogsByID/getSavedHistory/readSavedHistory/deleteSavedHistory`.
- Админ отвечает через `sendMessage` с `inputReplyToMonoForum` (или ответом на сообщение); ответ показывается от имени канала.
- Каналы, у которых флаг уже был включён, получают компаньон при старте.
- Любой ответ сервера с каналом, у которого включён Директ, теперь содержит и канал-компаньон (клиент ищет его в кэше по
  `linked_monoforum_id`; без него кнопка «Написать» ничего не делала).
- Ответ админа: клиент присылает `inputReplyToMessage` с `monoforum_peer_id` (и `reply_to_msg_id=0`), а не `inputReplyToMonoForum` -
  раньше такой ответ отклонялся (`MESSAGE_ID_INVALID`), теперь принимается оба варианта.
- Не реализовано: платные сообщения (звёзды не списываются), предложенные посты.
# Методы `channels.*`: реализованы все 61 (было 27)

Новые модули: `velkryn/methods/channels/channels.py` (RPC), `velkryn/channels_db.py` (хранилище), `tools/channels_admin.py` (коллекционные username).
Тест: `tools/test_channels_smoke.py` (173 проверки: все 34 новых метода, ошибки, права, журнал действий, заявки на вступление,
передача владения с реальной SRP-проверкой пароля). Новые таблицы/колонки создаются при старте и применяются к существующей БД сами.

## Новые методы
- **Сообщения**: `getMessages`, `deleteHistory` (для себя - per-viewer `available_min_id`; для всех - только владелец),
  `deleteParticipantHistory`, `readMessageContents` (+ `media_unread` для голосовых/кружков в каналах), `exportMessageLink`,
  `getMessageAuthor`, `reportSpam`, `reportAntiSpamFalsePositive`.
- **Настройки**: `toggleAntiSpam`, `toggleJoinToSend`, `toggleJoinRequest`, `toggleParticipantsHidden`, `toggleAutotranslation`,
  `toggleViewForumAsMessages` (на пользователя), `restrictSponsoredMessages`, `setBoostsToUnblockRestrictions`,
  `updatePaidMessagesPrice`, `setMainProfileTab`, `updateColor`, `updateEmojiStatus`, `editLocation`.
  Повторная установка того же значения -> `CHAT_NOT_MODIFIED`; значения видны в `channel` / `channelFull`.
- **Username**: `toggleUsername`, `reorderUsernames`, `deactivateAllUsernames`. Коллекционные username выдаёт оператор:
  `python3 tools/channels_admin.py assign-username <канал> <имя>`.
- **Владение**: `getFutureCreatorAfterLeave`, `editCreator` (проверка 2FA-пароля по SRP; без пароля - `PASSWORD_MISSING`).
- **Обсуждения**: `setDiscussionGroup`, `getGroupsForDiscussion`.
- **Списки**: `getInactiveChannels`, `getChannelRecommendations`, `getSendAs`, `getLeftChannels` (теперь настоящий).
- **Поиск**: `searchPosts`, `checkSearchPostsFlood` (10 бесплатных разных запросов в сутки, повторы бесплатны).
- **Журнал**: `getAdminLog` - события пишутся при всех действиях админов (смена названия/описания/фото/username,
  права админов, баны, вход/выход/приглашения, удаления, настройки, стикерпаки, локация и т.д.); фильтры, `admins`, `q`, постраничность.
- Вместе с `toggleJoinRequest`: `messages.hideChatJoinRequest`, `hideAllChatJoinRequests`, `getChatInviteImporters`,
  иначе вступление в канал с заявками было бы невозможным.

## Изменения поведения
- Ограниченный (restricted) участник теперь отдаётся как `channelParticipantBanned`; бан приоритетнее членства.
- Владелец, покидающий канал, передаёт владение (`future_creator`: сначала админы, затем старейшие участники).
- `joinChannel` / `importChatInvite` для забаненных - `USER_BANNED_IN_CHANNEL`; при включённых заявках - `INVITE_REQUEST_SENT`.
- `channelFull` теперь показывает slowmode, hidden_prehistory и реальный emojiset (раньше его затирало дублирующееся поле).
- `getParticipants` при скрытых участниках - `CHAT_ADMIN_REQUIRED` для не-админов.
- `delete_chat` теперь чистит и `chat_invites` / `chat_bans`, и всё, что добавлено этой работой (иначе падал FOREIGN KEY).

## Ограничения
- `getSendAs` возвращает только сам аккаунт (в `sendMessage` нет `send_as`).
- Звёзды не списываются (`searchPosts` с `allow_paid_stars` просто пропускает квоту).
- `join_to_send` и slowmode не принуждаются при отправке; `getMessages` не поддерживает replies/pinned.

# Методы `auth.*`: реализованы все 26 (было 9)

Новые модули: `velkryn/methods/auth/auth.py` (RPC), `velkryn/auth_db.py` (хранилище), `tools/auth_admin.py` (боты / веб-токены).
Тест: `tools/test_auth_smoke.py` (83 проверки: все методы, ошибки, одноразовость токенов, шифрованный `bindTempAuthKey`,
реальная проверка подписи passkey). Новые таблицы/колонки создаются при старте и применяются к существующей БД сами.

## Вход по коду
- **`auth.sendCode`** (перенесён в `auth.py`): проверяет номер (`PHONE_NUMBER_INVALID`), сбрасывает счётчик доставки,
  отдаёт `next_type` (app -> sms -> call). Код по-прежнему фиксированный (`11111`, можно переопределить
  `VELKRYN_LOGIN_CODE`) и пишется в лог.
- **`auth.resendCode`** (новое): тот же `phone_code_hash` и код, тип доставки sms, затем call, потом `SEND_CODE_UNAVAILABLE`.
  Чужой hash/номер: `PHONE_CODE_EXPIRED` / `PHONE_NUMBER_INVALID`.
- **`auth.resetLoginEmail`**, **`auth.checkPaidAuth`**: обязательной login-почты и платной авторизации здесь нет, поэтому
  оба метода валидируют сессию кода и повторно «доставляют» код по sms.
- **`auth.requestFirebaseSms`**, **`auth.reportMissingCode`**: проверяют сессию кода, пишут в лог, отвечают `true`.

## QR-вход
- **`auth.exportLoginToken`**: настоящий одноразовый токен (32 байта, `expires` теперь unix-время, 30 с; раньше всегда
  `b"levlam"` / `1000`). Каждый вызов выпускает новый токен. После `acceptLoginToken` возвращает `loginTokenSuccess`
  и привязывает сессию; для аккаунта с облачным паролем - `SESSION_PASSWORD_NEEDED` -> `auth.checkPassword`.
- **`auth.acceptLoginToken`**: подтверждает токен с авторизованного устройства и шлёт `updateLoginToken` устройству с QR.
  Ошибки: `AUTH_TOKEN_INVALID` / `EXPIRED` / `ALREADY_ACCEPTED`.
- **`auth.importLoginToken`**: для переноса между соединениями - принятый токен входит в аккаунт, непринятый возвращается как
  `loginToken`.

## Восстановление облачного пароля
- **`auth.requestPasswordRecovery`** (нужна почта восстановления, иначе `PASSWORD_RECOVERY_NA`), **`checkRecoveryPassword`**,
  **`recoverPassword`** (без `new_settings` пароль снимается). Работают и посреди входа (после `SESSION_PASSWORD_NEEDED`).
  Код - 6 цифр, действует 10 минут, 5 попыток; писем нет, код выводится в лог.

## Другие способы входа
- **`auth.exportAuthorization` / `auth.importAuthorization`**: одноразовые байты (10 минут), `DC_ID_INVALID` для чужого DC
  (DC один - 2), `AUTH_BYTES_INVALID`, `USER_ID_INVALID`.
- **`auth.importBotAuthorization`**: боты (`users.bot`, `users.bot_token`, токен `<id>:<секрет>`), создаются
  `python3 tools/auth_admin.py create-bot "Имя" username`. У бота в `user` стоит `bot=true`, телефон не отдаётся.
- **`auth.importWebTokenAuthorization`**: одноразовый веб-токен (`auth_admin.py web-token <телефон|id>`), учитывает 2FA.
- **`auth.initPasskeyLogin` / `auth.finishPasskeyLogin`**: WebAuthn - одноразовый challenge, проверка `clientDataJSON`,
  `rpIdHash`, флага UP, счётчика и подписи (ES256 / EdDSA / RS256). `rpId` = `VELKRYN_RP_ID` (по умолчанию `localhost`).
  `inputPasskeyCredentialFirebasePNV` отклоняется (проверить токен Google нечем). Чтобы было с чем входить, добавлены
  `account.initPasskeyRegistration`, `registerPasskey`, `getPasskeys`, `deletePasskey` (attestation не проверяется - self-hosted).

## Временные ключи
- **`auth.bindTempAuthKey`**: раньше всегда `true`. Теперь расшифровывает `encrypted_message` постоянным ключом и сверяет
  nonce / оба id ключей / session_id / `expires_at` / msg_id; иначе `ENCRYPTED_MESSAGE_INVALID`. Временный ключ работает
  как пользователь постоянного ключа до `expires_at` (`current_user`) и получает те же пуши (`db.get_sessions_for_user`).
- **`auth.dropTempAuthKeys`**: удаляет временные ключи текущего постоянного, кроме перечисленных в `except_auth_keys`.

## Прочее
- `to_tl_user`: `bot` / `bot_info_version` для ботов, телефон бота не показывается.
- Ограничения: DC один; SMS/почты нет (всё в логе); `signIn`, `signUp`, `checkPassword`, `cancelCode`, `logOut`,
  `resetAuthorizations` остались в `__main__.py` без изменений.

---

# «The admins of this group have restricted you from writing here» у приглашённого участника

- **Причина.** У обычной группы без ограничений сервер не отдавал `default_banned_rights` (`None`). Официальные клиенты
  понимают отсутствие этого поля как «обычным участникам ничего нельзя», поэтому писать мог только владелец/админ,
  а приглашённому поле ввода блокировалось. Настоящий Telegram всегда присылает это поле (объект со всеми `false`).
- **Исправление.** `to_tl_chat` всегда отдаёт `default_banned_rights` (все права разрешены, если ничего не ограничено);
  `to_tl_channel` - то же для супергрупп (у каналов-вещаний поля по-прежнему нет).
- Предыдущее исправление про `creator`/`admin_rights` у приглашённых остаётся в силе.

---

# Приглашённый в группу не мог писать («заблокирован владельцем»)

- **Причина.** `sync_updates` собирал `chats`/`users` один раз с точки зрения того, кто совершил действие, и рассылал
  этот же объект всем. Приглашённый получал группу с `creator=true` и полными `admin_rights` (как будто он владелец),
  а свою запись пользователя - без `self`; то же происходило при каждом сообщении владельца. Обратно владелец
  получал от участника группу с `creator=false` и без прав. Клиент кеширует эти объекты, отсюда странные состояния
  «заблокирован / нет прав». Для каналов так же уезжали чужие `banned_rights`/`admin_rights`.
- **Исправление.** Новый `_personalize_peers`: для каждого получателя `chats` и `users` пересобираются из БД с его
  точки зрения (`creator`, `left`, `admin_rights`, `banned_rights`, `self`). Работает для всех обработчиков,
  использующих `sync_updates` (createChat, addChatUser, sendMessage в группах и каналах, channels.* и т.д.).
- Тест: `tools/test_group_personalize_smoke.py` (10/10).

---

# Методы `core` (MTProto), `upload.*` и `updates.*`: дописаны все недостающие

Новые модули: `velkryn/methods/core/core_api.py`, `velkryn/methods/upload/upload_api.py`, `velkryn/upload_db.py`.
Тест: `tools/test_core_upload_smoke.py` (111 проверок, включая реальный шифрованный MTProto-обмен через `Client.recv()`).

## core
- **`get_future_salts`** (новое): отдаёт `num` (1..64) окон по часу. Ответ уходит «голым» `future_salts`, а не в `rpc_result`
  (так его ждут Telethon/tdlib/tdesktop). Соль везде одна (`Server.salt`) - то, что сервер реально подставляет в кадры.
- **`msgs_state_req`** (новое; раньше лежал в закомментированной строке): `msgs_state_info` с флагами по каждому `msg_id`
  (получено / обработано / ответ сформирован / слишком старый / из будущего). Учитываются и сообщения внутри `msg_container`.
- **`msg_resend_req`** (новое): повторно отправляет ответы из журнала последних отправленных сообщений (до 128 штук по
  128 КБ) под их прежними `msg_id`/`seq_no`.
- **`rpc_drop_answer`**: вместо вечного `rpc_answer_unknown` теперь `rpc_answer_dropped(msg_id, seq_no, bytes)` для
  уже отправленного ответа.
- **`destroy_session`**: `destroy_session_none` для неизвестной сессии (раньше всегда `ok`).
- **`destroy_auth_key`** (новое, и зашифрованный, и открытый вариант): ключ удаляется из памяти и БД, сессия разлогинивается,
  остальные соединения этого ключа закрываются; повторное использование ключа отвечает `-404` (клиент делает новый handshake).
- **`ping_delay_disconnect`**: теперь действительно закрывает соединение, если за `disconnect_delay` секунд не пришёл новый
  пинг (`0` снимает таймер). **`http_wait`**: принимается без ответа.
- **Обёртки**: `invokeAfterMsgs`, `invokeWithMessagesRange` (проверка диапазона), `invokeWithGooglePlayIntegrity`,
  `invokeWithApnsSecret`, `invokeWithReCaptcha` выполняют вложенный запрос; `invokeWithTakeout` -> `TAKEOUT_INVALID`
  (сессий takeout на сервере нет), `invokeWithBusinessConnection` -> `CONNECTION_ID_INVALID`.
- Убран сломанный обработчик `set_client_DH_params` (печатал и падал через голый `raise`).
- В `server.py` ответы `future_salts`/`msgs_state_info`/`msg_detailed_info` больше не заворачиваются в `rpc_result`;
  шифрование вынесено в `Client._seal`.

## upload
- **`saveFilePart` / `saveBigFilePart`**: проверки как у настоящего сервера - `FILE_PART_INVALID`, `FILE_PARTS_INVALID`
  (в т.ч. смена `file_total_parts` посреди загрузки), `FILE_PART_EMPTY`, `FILE_PART_TOO_BIG` (> 512 КБ),
  `FILE_PART_SIZE_INVALID` (не последняя часть большого файла: кратна 1 КБ и делит 512 КБ). Брошенные загрузки
  (части старше суток) чистятся автоматически (`upload_db.purge_stale_parts`).
- **`getFile`**: `OFFSET_INVALID` (offset < 0), `LIMIT_INVALID` (limit <= 0 или > 1 МБ); за концом файла возвращаются
  пустые байты (раньше `OFFSET_INVALID`, из-за чего клиент не мог корректно определить EOF).
- **`getFileHashes`** (новое): SHA-256 по блокам 128 КБ начиная с `offset`.
- **`getWebFile`** (новое): опубликованные через `upload_db.add_web_file(url, mime, data)` файлы; обложка аудио
  (`inputWebFileAudioAlbumThumbLocation`) - из ID3v2 (APIC/PIC) самого файла, иначе из сохранённой миниатюры; тайлы карты -
  `WEBFILE_NOT_AVAILABLE` (рендерера карт нет).
- **`getCdnFile` / `reuploadCdnFile` / `getCdnFileHashes`** (новое): CDN-DC у сервера нет и токены он не выдаёт ->
  `FILE_TOKEN_INVALID` (+ `OFFSET_INVALID`/`LIMIT_INVALID` для неверных аргументов).

## updates
- `getState` без авторизации -> `AUTH_KEY_UNREGISTERED` (раньше отдавал нули).
- `getDifference`: отрицательные `pts`/`qts` -> `PERSISTENT_TIMESTAMP_INVALID`, отрицательная `date` -> `DATE_EMPTY`.
- `getChannelDifference`: не `inputChannel` или несуществующий канал -> `CHANNEL_INVALID`, приватный канал не для
  участника -> `CHANNEL_PRIVATE` (раньше отвечал `channelDifferenceEmpty` и отдавал историю любому, знающему access_hash);
  `limit` ограничен 500.
- Модель `getDifference` по-прежнему «снимок текущего состояния», а не журнал событий - это осознанное ограничение
  проекта (см. комментарии в `__main__.py`).

## прочее
- `tools/test_profile_smoke.py`: проверка «bad access_hash -> DOCUMENT_INVALID» противоречила уже описанному поведению
  (несовпадение `access_hash` не блокирует `saveMusic`) - приведена в соответствие, 115/115.

---

# account.saveMusic: `DOCUMENT_INVALID` (unknown id)

- Причина: клиент ссылается на документ, которого нет в `media_files` (кеш клиента от старой БД или файл
  никогда не загружался на этот сервер). Создать файл из ничего нельзя - нужно заново отправить аудио в чат
  и добавить его в профиль.
- `unsave=True` теперь всегда отрабатывает (убирает запись из профиля, даже если файла уже нет) - раньше
  «битую» песню нельзя было удалить.
- При отказе из-за неизвестного id висячая запись в `saved_music` очищается, в лог пишется понятная подсказка.
- Несовпадение `access_hash` больше не блокирует сохранение (документ однозначно определяется id).

---

# `account.saveMusic` → `DOCUMENT_INVALID`

- Песней считались только документы с `audio/*` mime или атрибутом `documentAttributeAudio`. Часть клиентов загружает
  mp3 как обычный документ (`application/octet-stream`, без аудио-атрибута) — такие файлы отклонялись. Теперь песней
  считается и файл с аудио-расширением (`.mp3 .m4a .ogg .opus .flac .wav .aac ...`).
- В лог пишется причина отказа (`unknown id` / `access_hash mismatch` / `not audio` с mime и атрибутами).

---

# `account.updatePersonalChannel` и музыка в профиле

- **`account.updatePersonalChannel`** (новое): выбрать канал, который показывается в профиле. Принимает только публичный
  канал-вещание (broadcast), где вы создатель/админ (`CHANNEL_INVALID`, `CHAT_ADMIN_REQUIRED`, `CHANNEL_PRIVATE`);
  `inputChannelEmpty` убирает канал. Хранится в таблице `personal_channel`. В `users.getFullUser` теперь есть
  `personal_channel_id`, `personal_channel_message` (id последнего поста) и сам канал в `chats`. Если канал удалён
  или потерял username, он просто перестаёт показываться. После смены профиль обновляется у всех, кто вас знает.
  `channels.getAdminedPublicChannels(for_personal=true)` теперь отдаёт только каналы-вещание.
- **Музыка пропадала сразу после установки.** Песни сохранялись (`account.saveMusic`), но `users.getFullUser` не
  заполнял `userFull.saved_music`; клиент после сохранения перечитывает профиль и затирал только что добавленную
  песню. Теперь `saved_music` = первая сохранённая песня (с учётом приватности `SavedMusic`), а после
  `saveMusic` остальным сессиям уходит `updateUser`.
- Тесты: `tools/test_profile_smoke.py` 114/114.

---

# Список Posts пустой: клиент шлёт `offset_id=-1`

- По логу: `stories.getPinnedStories(offset_id=-1, limit=9)` → сервер считал `1 on profile, page of 0`. Клиент
  использует `-1` как «с самой новой», а фильтр `story_id < offset_id` при `-1` не пропускал ничего, поэтому первая
  страница всегда была пустой (при `count=1`). Теперь `offset_id <= 0` = «с начала» (`getPinnedStories`,
  `getStoriesArchive`, внутренние выборки в `db.py`). Это и была главная причина пустого Posts.

---

# Шквал запросов `getStickerSet(RestrictedEmoji)` и не грузящийся список Posts

- Клиент запрашивает официальный набор `RestrictedEmoji` по имени. Сервер отвечал `STICKERSET_INVALID`, клиент
  повторял запрос сотни раз в секунду, это забивало соединение, и остальные запросы (список Posts и др.) не
  успевали выполниться. Теперь на известные встроенные имена (`RestrictedEmoji`, `AnimatedEmojies`,
  `EmojiAnimations`, `StatusEmojiDefault` и др.) возвращается пустой валидный официальный набор.

---

# История пропадала из списка после перезахода (остаётся только ободок у аватарки)

- **Причина.** Клиент запрашивает `stories.getAllStories` дважды: основной ряд над списком чатов (`hidden=false`) и папку
  «скрытые истории» (`hidden=true`). Сервер игнорировал оба флага и каждый раз отдавал один и тот же полный список (с
  вашей собственной историей первой). Из-за второго ответа клиент после запуска перекладывал все истории, включая вашу,
  в «скрытые», и в основном ряду она исчезала; доступным оставался только ободок у аватарки (он идёт из
  `user.stories_max_id`, другой путь).
- **Исправление** (`stories.getAllStories`): `hidden=false` — все, кого вы не скрывали, ваша история всегда первая;
  `hidden=true` — только скрытые через `togglePeerStoriesHidden`, ваша там никогда не появляется; `next=true` отдаёт
  пустую страницу (раньше дублировал весь список).
- Список «Posts»: всё, что отдаёт `stories.getPinnedStories`, теперь помечается `pinned=true` (раньше активная
  история без закрепления уходила клиенту как «не закреплена», и клиент мог не рисовать её в сетке).
- В лог добавлены строки `stories.getPinnedStories ...` и `stories.getAllStories ...` — по ним видно, что реально
  запросил клиент и сколько историй отдал сервер.
- Тест `tools/test_stories_smoke.py` дополнен проверками этих случаев (38/38).

---

# Список историй в профиле («Posts»): вечная загрузка и пустой список

- **`stories.getAlbums` падал на чужом профиле** (`PEER_ID_INVALID` для любого пользователя, кроме себя). Клиент
  запрашивает альбомы при открытии «Posts» у ЛЮБОГО пользователя, получал ошибку и крутил загрузку вечно.
  Теперь отвечает для любого профиля; чужой видит только альбомы, где есть доступные ему истории.
- **Список «Posts» показывал только закреплённые истории** (`db.get_pinned_stories`), а свежая незакреплённая история
  была доступна только через ободок аватарки. Новый `db.get_profile_stories`: закреплённые + ещё активные,
  сначала «закреплённые наверх», затем новые сверху. Это и есть «посмотреть историю через список».
- **Постраничная загрузка** `stories.getPinnedStories`: приватность теперь применяется ко всему списку ДО нарезки на
  страницы (раньше страница обрезалась, потом фильтровалась — у чужого получались пустые/короткие страницы и неверный
  `count`). `pinned_to_top` содержит только доступные зрителю истории.
- `users.getFullUser.stories_pinned_available` считается по тому же списку (вкладка «Posts» появляется и когда есть
  только активная история).
- **Любое исключение в обработчике RPC раньше оставляло запрос без ответа** (бесконечная загрузка в клиенте).
  Теперь `Client._run_handler` логирует его и отвечает `rpc_error 500`.
- Тест `tools/test_stories_smoke.py` расширен до 32 проверок (владелец/контакт/посторонний, пагинация, getAlbums чужого
  профиля).

---

# Живые обновления, часть 2: «вечная загрузка» истории и удалённая история у другого аккаунта

- **Вечная загрузка своей истории.** Пуш «на свои другие устройства» уходил и на соседние сокеты той же сессии
  (приложение держит несколько соединений). `updateStory` приходил раньше ответа на `stories.sendStory`
  (с `updateStoryID`), клиент не мог связать его со своей отправкой, и история оставалась «в загрузке».
  Теперь `Server.push_to_users(..., exclude_same_session=True)` пропускает все соединения того же `auth_key`,
  что и запрашивающий (используется в пушах историй, профиля и контактов).
- **Удалённая история оставалась у другого аккаунта.** Публичная история («все») рассылалась только «знакомым»
  (переписка / общие группы / контакты). Совсем чужой аккаунт (новый, без переписки и контактов) не получал ни
  самой истории, ни её удаления (`storyItemDeleted`). Теперь для `everyone` адресат любой залогиненный аккаунт
  (`db.get_users_with_sessions`), как и в `stories.getAllStories`.
- Тест расширен (39 проверок): соседний сокет не получает пуш, посторонний аккаунт получает публичную историю и её удаление.

---

# Живые обновления: «всё приходит только после перелогина»

Причины (все найдены воспроизведением в `tools/test_live_push_smoke.py`: на старом коде 24 из 35 проверок красные):

1. **Кому рассылать.** `db.get_known_peer_user_ids` знал только тех, с кем была переписка или общая группа.
   Адресная книга (в обе стороны) и близкие друзья не учитывались, поэтому контакт без переписки не получал
   живых пушей вообще (истории, профиль) и видел всё только после нового входа. Теперь учитываются оба направления.
2. **Объект пользователя в пуше собирался без получателя.** У контакта затирались `contact` / `mutual_contact`
   и имя, под которым он сохранён (контакт «пропадал» из списка до перелогина), и пропадал статус; заодно
   рассылка шла в обход приватности номера/фото. Теперь `user` строится отдельно для каждого получателя
   (`push_user_changed`, `story_update_envelope`).
3. **Свои другие устройства не получали ничего.** Пуши историй и профиля шли только чужим. Теперь вторая
   сессия владельца получает всё то же (запрашивающее соединение пропускается, оно получает RPC-ответ).
4. **Обработчики, которые вообще ничего не рассылали:**
   - истории: `togglePinned` (список историй на странице профиля), `editStory`/`deleteStories` (свои устройства),
     `togglePeerStoriesHidden` (флаг `stories_hidden` теперь отдаётся в `user`);
   - профиль: `account.updateProfile`, `account.updateUsername`, `account.setPrivacy`
     (после смены приватности собеседники сразу получают объект с учётом новых правил);
   - контакты: `addContact`, `acceptContact`, `deleteContacts`, `deleteByPhones`, `importContacts` теперь
     обновляют и другую сторону; `editCloseFriends` обновляет флаг `close_friend` на других устройствах;
   - видимость историй при изменении адресной книги, близких друзей и блокировок
     (`sync_story_visibility`): история «для контактов» появляется/исчезает у человека сразу после добавления/
     удаления контакта, «близкие друзья» и «скрыть истории от» работают так же.
5. Адресаты истории теперь включают явно выбранных пользователей (`selected`), даже без переписки.

Что не меняли: онлайн-статус (`account.updateStatus` по-прежнему заглушка, статус обновляется при запросах),
порядок «закреплённых наверху» историй (в TL нет отдельного апдейта, клиент перечитывает список).

Запуск теста: `DISABLE_HR=1 python3 tools/test_live_push_smoke.py`

---

# photos / langpack / users: добивка пространств имён

Новые файлы: `velkryn/profile_db.py` (хранилище), `velkryn/methods/users/profile.py` (RPC),
`tools/test_profile_smoke.py` (тест, 98 проверок). Таблицы создаются при старте (`CREATE IF NOT EXISTS`),
существующая БД не ломается. Теперь `photos`, `langpack` и `users` реализованы полностью (5/5, 5/5, 7/7).

- **`photos.uploadContactProfilePhoto`**: личное фото контакта (`save`, видит только тот, кто его поставил;
  нужен контакт, иначе `CONTACT_ID_INVALID`) и предложение фото пользователю (`suggest`: служебное сообщение
  `messageActionSuggestProfilePhoto`, `USER_IS_BLOCKED` если заблокировали). Без флагов = `save`; `save` без
  файла сбрасывает личное фото. Личное фото приходит как `user.photo` с флагом `personal` (перекрывает
  приватность «Фото профиля») и как `userFull.personal_photo`; скачивается через `upload.getFile`
  (`inputPhotoFileLocation` / `inputPeerPhotoFileLocation`) только его владельцем. Предложенное фото принимается
  обычным `photos.updateProfilePhoto` (попадает в историю фото получателя). Видео не поддерживается
  (`VIDEO_FILE_INVALID`), как и в остальном проекте.
- **`langpack.getDifference`, `langpack.getLanguage`** (и `getLangPack` теперь читает те же данные): языки
  лежат в `data/langpacks/<lang_code>.json` (или `data/langpacks/<lang_pack>/<lang_code>.json` для
  конкретного приложения): `{"version": 3, "name": "...", "native_name": "...", "plural_code": "ru",
  "strings": {"key": "text", "plural_key": {"one": "...", "few": "...", "many": "...", "other": "..."}}}`.
  `getDifference` отдаёт строки, если `from_version` меньше версии файла, иначе пусто. Без файлов работают
  встроенные `en` и `grz` с пустым набором строк (клиент берёт свои встроенные тексты). Неизвестный код в
  `getLanguage` = `LANG_CODE_NOT_SUPPORTED`. `getLangPack` теперь возвращает запрошенный `lang_code`
  (раньше всегда `US`).
- **`users.getRequirementsToContact`**: по `global_privacy_settings.new_noncontact_peers_require_premium`
  у адресата: не-контакт получает `requirementToContactPremium` (Premium на сервере ни у кого нет), остальные,
  неизвестные и «я сам» получают `requirementToContactEmpty`; порядок и длина списка сохраняются.
  Платные сообщения (stars) не хранятся, поэтому `requirementToContactPaidMessages` не возвращается.
- **`users.setSecureValueErrors`**: метод только для ботов; ботов и Telegram Passport на сервере нет, поэтому
  обычному пользователю отвечает `BOT_METHOD_INVALID` (неизвестный пользователь: `USER_ID_INVALID`).
- **`users.getSavedMusic` / `users.getSavedMusicByID`**: музыка в профиле (с `hash` / `savedMusicNotModified`,
  `offset` / `limit`, приватность `SavedMusic`). Чтобы список можно было наполнить, добавлены
  **`account.saveMusic`** (`unsave`, `after_id`; принимает только аудио-документы, иначе `DOCUMENT_INVALID`) и
  **`account.getSavedMusicIds`**.

Запуск теста: `DISABLE_HR=1 python3 tools/test_profile_smoke.py`

---

# Контакты (все методы `contacts.*`)

Новые файлы: `velkryn/contacts_db.py` (хранилище), `velkryn/methods/contacts/contacts.py` (RPC),
`tools/test_contacts_smoke.py` (тест, 112 проверок). Миграция при старте, существующая БД не ломается:
люди, с которыми уже была переписка, один раз переносятся в адресную книгу, так что список контактов
и аудитория приватности «Мои контакты» не сжимаются.

- **Адресная книга**: `getContacts` (с `hash` / `contactsNotModified`), `getContactIDs`, `getStatuses`,
  `importContacts` (номера без аккаунта уходят в телефонную книгу и становятся контактами, когда номер
  зарегистрируется), `addContact` (имя, заметка, `add_phone_privacy_exception`), `acceptContact`,
  `deleteContacts`, `deleteByPhones`, `updateContactNote`, `getSaved`, `resetSaved`.
  Пользователь, которого видит владелец книги, приходит с флагами `contact` / `mutual_contact`, с тем
  именем и номером, под которыми он сохранён, и со статусом (онлайн / был в сети, с учётом приватности).
- **Блокировки**: `block`, `unblock`, `getBlocked`, `setBlocked`, `blockFromReplies`; режим
  `my_stories_from` (скрыть мои истории) хранится отдельным списком. Заблокированный больше не может
  писать (`USER_IS_BLOCKED`), другим сессиям уходит `updatePeerBlocked`.
- **Поиск**: `search` (мои контакты/диалоги/чаты + глобальный поиск по username от 3 символов),
  `resolveUsername`, `resolvePhone` (с учётом приватности номера).
- **Топ-пиры**: `getTopPeers` (все категории, рейтинг с затуханием, `hash`), `resetTopPeerRating`,
  `toggleTopPeers`; рейтинг растёт при отправке сообщений.
- **Прочее**: `exportContactToken` / `importContactToken`, `editCloseFriends` (теперь реально влияет на
  видимость историй), `getLocated` (люди рядом), `getSponsoredPeers` (пусто), `getBirthdays` (теперь
  и по адресной книге).
- `messages.getPeerSettings` и `userFull.settings` отдают настоящие `add_contact` / `block_contact` /
  `share_contact`; в `userFull` появились `note` и `blocked_my_stories_from`.
- Истории «для контактов» и «близким друзьям» используют настоящую адресную книгу и список близких
  друзей; список «скрыть истории от» и блокировка скрывают истории.
- Старые заглушки `contacts.*` из `__main__.py` удалены (иначе они перехватывали вызовы).

Собеседники по личным сообщениям автоматически попадают в список контактов (как раньше). Если контакт
удалён вручную (`deleteContacts`), сам он больше не возвращается; `addContact` его вернёт.

Запуск теста: `DISABLE_HR=1 python3 tools/test_contacts_smoke.py`

---

# День рождения и Chat Settings (темы, обои, цвета)

Новые файлы: `velkryn/chat_settings_db.py` (хранилище), `velkryn/methods/account/chat_settings.py` (RPC),
`tools/test_chat_settings_smoke.py` (тест, 74 проверки). Миграция при старте, существующая БД не ломается.

- **День рождения**: `account.updateBirthday` (валидация даты/високосного года, `BIRTHDAY_INVALID`,
  очистка), `userFull.birthday` с учётом приватности `Birthday`, `contacts.getBirthdays`,
  `users.suggestBirthday` (служебное сообщение `messageActionSuggestBirthday`). После изменения
  рассылается `updateUser`.
- **Цвета**: `account.updateColor` (имя и профиль, эмодзи фона), `help.getPeerColors` /
  `getPeerProfileColors` (с hash/NotModified), `user.color` / `user.profile_color`.
- **Темы чата**: `account.getChatThemes` (12 встроенных тем с day/night-палитрами),
  `account.getUniqueGiftChatThemes`, `messages.setChatTheme` для личных чатов, групп и каналов
  (общая для всех участников; служебное сообщение, пуши, права админа), `userFull.theme`,
  `chatFull/channelFull.theme_emoticon`.
- **Обои**: `account.getWallPapers` (12 встроенных + загруженные), `getWallPaper`, `getMultiWallPapers`,
  `uploadWallPaper`, `saveWallPaper`, `installWallPaper`, `resetWallPapers`,
  `messages.setChatWallPaper` (только для меня / `for_both`, `revert`, сброс, применение из сообщения по
  `id`, свои цвета/градиенты, каналы/супергруппы), `updatePeerWallpaper`, `userFull.wallpaper`,
  `channelFull.wallpaper`, сообщения `messageActionSetChatWallPaper`.
- **Облачные темы**: `account.createTheme/updateTheme/getTheme/getThemes/saveTheme/installTheme`.
- Заглушка `account.getThemes` из `__main__.py` удалена (заменена реальной реализацией).

Запуск теста: `DISABLE_HR=1 python3 tools/test_chat_settings_smoke.py`

---

# `msg_key mismatch ... dropping packet` (диагностика и восстановление)

Предупреждение приходит на пакетах с правильным `auth_key_id`, значит дело не в смене
ключа. Причина не установлена. Замечено только, что битыми были пакеты крупнее ~500 байт,
а мелкие проходили. В `Client.decrypt` добавлено:
- Восстановление: если транспорт отдал лишние байты в хвосте, ищется точка обрезки, при
  которой `msg_key` сходится (расшифровка IGE каузальна, префикс остаётся верным);
  совпадение `msg_key` - криптографическое доказательство, что пакет настоящий.
  В логе: `recovered packet by trimming N trailing byte(s)`.
- Диагностика: при отбрасывании пишется число байт шифротекста, тип транспорта
  (`TCPAbridgedObfuscated`, `TCPPaddedIntermediateObfuscated`, ...) и первые 8 байт.

---

# Ещё пять нереализованных методов из лога (`Not implemented`)

- `messages.getEmojiKeywords` / `getEmojiKeywordsDifference` - подсказки эмодзи при вводе.
  Ключевые слова берутся из `keywords` стикеров (`createStickerSet`/`changeSticker`);
  встроенного словаря эмодзи на сервере нет, пока стикеров с ключевыми словами нет - ответ пустой.
- `payments.getStarsStatus` - нулевой баланс Stars/TON без транзакций (экономики нет).
- `messages.getAvailableEffects` - пустой список эффектов сообщений.
- `messages.getMessagesReactions` - пустой `updates` (реакции пока не хранятся).
- `messages.getOnlines` - число участников группы/канала с живым соединением.

---

# Исправления по логу Termux (транспорт / getDifference)

- **`updates.getDifference` под новым id `25939651`.** Новый клиент шлёт этот запрос с
  тем же набором полей (`flags, pts, pts_total_limit, date, qts`), но другим номером
  конструктора - сервер отвечал `INPUT_CONSTRUCTOR_INVALID_25939651`, и клиент не мог
  догнать пропущенные апдейты (вероятная причина «сообщение/уведомление не приходят»).
  Добавлен алиас в `api.tl` и `api_tl.py`; обрабатывается тем же хендлером.
  Формат ответа (`updates.difference*`) не менялся - если клиент всё равно
  не принимает ответ, пришлите лог.
- **Пакеты, расшифрованные чужим ключом.** `decrypt` слепо использовал ключ, закешированный
  на соединении; при пакете с другим `auth_key_id` получался мусор, который выглядел как
  «Unknown request payload (800 bytes)». Теперь ключ переопределяется по `auth_key_id`
  (лог: `auth_key_id changed ...`), а после расшифровки проверяется `msg_key`
  (MTProto 2.0); при несовпадении пакет отбрасывается (`msg_key mismatch ... dropping`).
- Пустой зашифрованный пакет больше не даёт трейсбэк.
- При неизвестном конструкторе в лог пишется hex начала запроса.

---

# Система стикеров (полная реализация)

Новые файлы: `velkryn/sticker_db.py` (хранилище), `velkryn/methods/messages/stickers.py` (RPC),
`tools/stickers_admin.py` (загрузка паков), `tools/test_stickers_smoke.py` (тест, 87 проверок).

## Что умеет

- **Наборы**: стикеры (webp/png), анимированные (`.tgs`), видео (`.webm`), маски и
  наборы кастом-эмодзи. Таблицы: `sticker_sets`, `sticker_set_items`,
  `user_sticker_sets`, `recent_stickers`, `faved_stickers`, `saved_gifs`,
  `featured_read`, `media_attached_stickers` (+ колонки `chats.stickerset_id`,
  `chats.emoji_stickerset_id`; миграция при старте, существующая БД не ломается).
- **Чтение**: `getAllStickers`/`getMaskStickers`/`getEmojiStickers` (с настоящим
  Telegram-hash и `NotModified`), `getStickerSet` (по id/short_name, встроенные
  animated-emoji/dice-наборы отвечают пустым набором вместо ошибки), `getStickers`
  (по эмодзи), `searchStickers`, `searchStickerSets`, `searchEmojiStickerSets`,
  `getMyStickers`, `getCustomEmojiDocuments`, `getAttachedStickers`.
- **Мои наборы**: `installStickerSet`, `uninstallStickerSet`, `toggleStickerSets`
  (archive/unarchive/uninstall), `reorderStickerSets`, `getArchivedStickers`;
  лимит 200 установленных (лишние уходят в архив, ответ `InstallResultArchive`).
- **Списки**: `getRecentStickers`/`saveRecentSticker`/`clearRecentStickers`
  (в т.ч. `attached`), `getFavedStickers`/`faveSticker` (лимит 5 -> `STICKERS_TOO_MUCH`),
  `getSavedGifs`/`saveGif`.
- **Витрина**: `getFeaturedStickers`, `getFeaturedEmojiStickers`, `getOldFeaturedStickers`,
  `readFeaturedStickers` (флаг `unread` per-user).
- **Создание/редактирование** (`stickers.*`): `createStickerSet`, `addStickerToSet`,
  `removeStickerFromSet`, `changeStickerPosition`, `changeSticker`, `replaceSticker`,
  `renameStickerSet`, `setStickerSetThumb`, `deleteStickerSet`, `checkShortName`,
  `suggestShortName`. Валидация как в Telegram: short_name (латиница, без `__`),
  формат по magic-байтам, размер файла, <=512px, эмодзи, `STICKERS_EMPTY`,
  один документ - один набор, править набор может только владелец.
  (Своих наборов - только для себя: ботов на сервере нет.)
- **Отправка стикера**: обычный `messages.sendMedia` + `inputMediaDocument`.
  `update_stickersets_order` поднимает набор наверх; в группах проверяется право
  `send_stickers` (`CHAT_SEND_STICKERS_FORBIDDEN`), GIF - `send_gifs`; стикер нельзя
  положить в альбом. Атрибут `documentAttributeSticker` всегда актуален
  (переименование/смена эмодзи видны в старых сообщениях); после удаления набора
  старые стикеры в истории продолжают открываться.
- **Файлы**: `upload.getFile` отдаёт `inputStickerSetThumb` (иконка набора) и
  превью статичных стикеров по `thumb_size`; для `.tgs`/`.webm` правильный mime.
- **Стикеры на фото/видео**: `inputMediaUploaded*.stickers` -> `photo.has_stickers`,
  `documentAttributeHasStickers`, `getAttachedStickers`.
- **Группы**: `channels.setStickers` / `setEmojiStickers` (нужен `change_info`),
  `channelFull.stickerset/emojiset`, `can_set_stickers`.
- **Живые апдейты другим сессиям**: `updateNewStickerSet`, `updateStickerSets`,
  `updateStickerSetsOrder`, `updateRecentStickers`, `updateFavedStickers`,
  `updateSavedGifs`, `updateReadFeaturedStickers`.
- Удалены старые пустые заглушки (`getStickerSet`, `getStickers`, `getFeaturedStickers`,
  `getFavedStickers`).

## Как наполнить сервер стикерами

На пустом сервере наборов нет - клиент сам их создаёт через @Stickers-подобный
интерфейс (`stickers.createStickerSet`), либо загрузите пак с диска:

    python3 tools/stickers_admin.py import ./my_pack my_pack "Мой пак" --featured
    python3 tools/stickers_admin.py list

Эмодзи берётся из имени файла (`1F600.webp`, `😀_smile.webp`) или из `--emoji`.
Пак с `--featured` виден всем во вкладке «Рекомендуемые».

## Проверка

    DISABLE_HR=1 python3 tools/test_stickers_smoke.py    # 87/87
    DISABLE_HR=1 python3 tools/test_stories_smoke.py     # регрессия, 25/25

Тест гоняет настоящие хендлеры, каждый запрос и ответ проходит через TL-кодек
(сериализация -> разбор), так что несоответствие схеме ловится тут, а не на клиенте.
Живого прогона на Android здесь нет (нет сети) - проверьте вручную: открыть панель
стикеров, установить пак по ссылке `t.me/addstickers/<short_name>`, отправить
стикер со второго аккаунта.

## Ограничения

- Нет ботов/`@Stickers` и премиум-логики; наборы кастом-эмодзи работают, но без premium-гейта.
- `getStickers` ищет только по установленным наборам пользователя; `searchStickers` - по всем.
- Пуш обновлений списков не нумеруется pts (в Telegram эти апдейты тоже вне pts).
- Реакции в этот проход не входили (только стикеры).

---

# Отправка медиа (messages.sendMedia / sendMultiMedia / uploadMedia)

Симптомы: `messages.sendMedia` (фото/файлы) падал с `No handler found for
messages.sendMedia` — RPC вообще не был реализован, был только текстовый
`messages.sendMessage`.

## Что сделано

1. **`db.py`**: новая таблица `media_files` (фото/документы — mime, размеры,
   миниатюра, атрибуты); в `messages` добавлены колонки `media`/`media_kind`/
   `grouped_id`/`random_id` (последняя — чтобы повторно присланный запрос с тем
   же `random_id`, например после разрыва связи, не создавал сообщение дважды).
2. **`__main__.py`**: реализованы `messages.sendMedia`, `messages.sendMultiMedia`
   (альбомы) и `messages.uploadMedia`. Поддержаны: фото (`inputMediaUploadedPhoto`/
   `inputMediaPhoto`), документы/видео/войсы/gif/round (`inputMediaUploadedDocument`/
   `inputMediaDocument`, тип определяется по `DocumentAttribute`), геолокация, венью,
   контакт, dice. Всё работает и в личке, и в группе, и в канале — по той же схеме
   update'ов (pts, push другому клиенту), что и `messages.sendMessage`.
   Определение ширины/высоты фото — свой парсер JPEG/PNG/WEBP/GIF без внешних
   зависимостей.
   `messages.search` / `messages.getSearchCounters`: фильтры `inputMessagesFilterPhotos`
   /`Video`/`Document`/`Gif`/`Voice`/`Music`/`RoundVoice`/`RoundVideo`/`Contacts`/`Geo`
   теперь реально ищут по сохранённому `media_kind`, а не всегда возвращают пусто.
   `upload.getFile` теперь отдаёт не только аватары/фото историй, но и
   `inputPhotoFileLocation`/`inputDocumentFileLocation` из `media_files`, с правильным
   `storage.FileType` по mime (раньше всегда был жёстко `storage.fileJpeg`, из-за чего
   любое не-JPEG вложение открывалось некорректно).
   Дедупликация по `random_id` сделана **до** разбора `InputMedia`: `db.assemble_file`
   удаляет части файла при сборке, так что повторный (retry) запрос, пытающийся
   разобрать уже собранный и удалённый файл, падал с `PHOTO_INVALID_DIMENSIONS` —
   проверка на уже отправленное сообщение теперь идёт первой.
3. **Баг в `tl/types.py` (найден по ходу)**: кодирование double-полей
   (`GeoPoint.lat/long`, `documentAttributeVideo/Audio.duration` и т.п.) было
   сломано — `write_builtin` проверял `isinstance(typ, float)` вместо
   `issubclass(typ, float)` (`typ` тут всегда класс `float`, а не число), из-за
   чего любой исходящий объект с double всегда падал с `TypeError: Invalid type,
   couldn't serialize`. Раньше это не всплывало, т.к. double нигде не
   отправлялся сервером. Однострочный фикс.

## Проверено

Локальным тест-харнессом (сервер поднимается без реальной сети, RPC вызываются
напрямую): загрузка файла по частям → `sendMedia` (фото и видео) → сообщение
сохраняется с правильным `media`/`media_kind` → push второму аккаунту с полным
`MessageMedia` → повторная отправка с тем же `random_id` идемпотентна → скачивание
обратно через `upload.getFile` побайтово совпадает с исходником → `messages.search`
с `inputMessagesFilterPhotos` находит сообщение. Отдельно проверены geo/venue/dice,
альбом (`sendMultiMedia`, 2 фото) и отправка фото в группового чата.

# Что изменено (добавление админа: группа/канал, слой 223+)

Симптомы: при добавлении админа в канал — `INPUT_CONSTRUCTOR_INVALID_9A98AD68`,
в группе — `Not implemented` (по факту `Not implemented: messages.migrateChat`).

## Причина (канал)

Схема сервера (`tools/resources/api.tl`, `velkryn/tl/generated/api_tl.py`) — слой 222,
а клиент говорит на слое 223+. В 223 метод `channels.editAdmin` поменял раскладку и id:
`d33c8902 ... rank:string` -> `9a98ad68 flags:# ... rank:flags.0?string`. Сервер не знал
`9a98ad68` и отвечал «invalid constructor». Обработчик `channels.editAdmin` сам по себе
был рабочий.

## Правки

1. Схема (`api.tl` + `api_tl.py`): добавлены `channels.editAdmin#9a98ad68` (старый
   `d33c8902` оставлен для клиентов слоя 222, напр. вендорного Telethon),
   `messages.editChatParticipantRank#a00f32b0`, `updateChatParticipantRank#bd8367b9`,
   флаг `manage_ranks` (бит 18) в `chatAdminRights`, флаги `edit_rank` (26) и
   `send_reactions` (27) в `chatBannedRights`. Правки в `api_tl.py` сделаны вручную в
   том же формате, что и генератор (у `tools/gen_tl.py` нужны black/jinja2/сеть) — и
   продублированы в `api.tl`, так что повторная генерация их не потеряет.
2. `channels.editAdmin`: если флаг `rank` не передан — прежний тег сохраняется
   (в 222 пустая строка по-прежнему сбрасывает тег). Тег: до 16 символов, без эмодзи
   (`ADMIN_RANK_INVALID`, `ADMIN_RANK_EMOJI_NOT_ALLOWED`).
3. Новый обработчик `messages.editChatParticipantRank` (обычные группы и супергруппы):
   создатель и админы с `manage_ranks` меняют тег любому, остальные — только себе и только
   если `edit_rank` не запрещён (дефолтные права чата / личное ограничение). Для обычной
   группы шлётся `updateChatParticipantRank`, для админов супергруппы —
   `updateChannelParticipant`.
4. `db.py`: `manage_ranks` в `ADMIN_RIGHT_FIELDS`, `edit_rank`/`send_reactions` в
   `BANNED_RIGHT_FIELDS`, `db.KEEP_RANK`, `db.set_participant_rank`.
5. `server.py`: сервер запоминает слой клиента из `invokeWithLayer` (`Client.layer`);
   `updateChatParticipantRank` не отправляется соединениям со слоем < 223.
6. `server.py`: ответ 501 теперь `Not implemented: <метод>` (и `logger.error` с именем
   метода) — в диалоге ошибки на клиенте сразу видно, какой RPC не реализован.

## Группа: `Not implemented: messages.migrateChat`

Добавляя админа в обычную группу, клиент сначала конвертирует её в супергруппу
(`messages.migrateChat`), а потом зовёт `channels.editAdmin` уже для нового канала.
Обработчика не было — отсюда «Not implemented». Теперь он есть:

- `db.migrate_chat_to_megagroup`: создаётся НОВЫЙ пир (новый id и access_hash, kind
  `megagroup`), переносятся название, фото, about, дефолтные права и все участники
  (админские права и теги сохраняются, создатель получает полный набор прав).
  Старая группа остаётся деактивированной (`chats.migrated_to_id`), её история читается;
  новая ссылается на неё (`chats.migrated_from_id` -> `channelFull.migrated_from_chat_id`
  / `migrated_from_max_id`). Колонки добавляются миграцией в `init_db`.
- Сервисные сообщения: `messageActionChatMigrateTo` в старой группе и
  `messageActionChannelMigrateFrom` в новой.
- Ответ: `updateNewMessage` + `updateChannel` + `updateNewChannelMessage`, в `chats` —
  старая группа (`deactivated`, `migrated_to`) и новый канал; то же уходит остальным
  участникам. Только создатель может конвертировать (`CHAT_ADMIN_REQUIRED`), повторный
  вызов возвращает уже созданную супергруппу.
- Мигрированная группа скрыта из списка диалогов; отправка в неё, `editChatAdmin` и
  `addChatUser` для неё дают `CHAT_ID_INVALID`/`PEER_ID_INVALID`.

Что нужно знать: в реальном Telegram история старой группы подтягивается в новую по
`migrated_from_*`; здесь она читается из старого чата, но в новую не копируется.

---

# Что изменено (аватарки/фото не отображаются - каналы, профили, чаты)

Причина: в `help.getConfig` адрес DC 2 (`dc_options`) был захардкожен как
`ip_address: "127.0.0.1"`. Этот адрес - не адрес, на котором слушает сам
сервер (`Server.HOST` = `0.0.0.0`, см. `server.py`), а адрес, на который
**клиент** переподключается для файловых операций: официальные клиенты
Telegram открывают отдельное соединение именно на DC из `dc_options` для
`upload.getFile`/`upload.saveFilePart` - в том числе для скачивания любого
аватара (профиль, чат, канал) и вообще любых медиа. Основное соединение
(сообщения, обновления, все остальные RPC) при этом работает нормально,
потому что использует уже открытый клиентом сокет - отсюда и картина
«всё работает, кроме аватарок»: клиент, запущенный не на той же машине,
что и сервер, пытался открыть файловое соединение на `127.0.0.1` (то есть
сам на себя) и просто не мог его установить.

Правка (`velkryn/__main__.py`): адрес теперь берётся из новой переменной
окружения `VELKRYN_PUBLIC_IP` (по умолчанию по-прежнему `"127.0.0.1"` -
поведение для локального запуска клиента и сервера на одной машине не
изменилось), порт - из фактического `pilt.port` вместо второго
захардкоженного `4430`. Для реального деплоя (сервер не на одной машине с
клиентом) нужно выставить `VELKRYN_PUBLIC_IP=<реальный внешний IP сервера>`
перед запуском.

Сама логика скачивания/хранения аватарок (`photos.uploadProfilePhoto`,
`photos.getUserPhotos`, `upload.getFile` для `inputPeerPhotoFileLocation`/
`inputPhotoFileLocation`, `messages.editChatPhoto`/`channels.editPhoto`,
таблица `user_photos`) не трогалась - она уже была реализована верно, дело
было только в адресе, который сервер сообщает клиенту для файлового
соединения.

---

# Что изменено (сообщения/уведомления не доходят до второго аккаунта на Android)

Проверено прогоном через тест-харнесс (две-три «сессии», реальные хендлеры
`__main__.py` + sqlite): DM, группа, супергруппа, getState/getDifference,
readHistory. Живого прогона на настоящем Android тут нет (нет сети/tgcrypto).

## Причины и правки

1. **pts был глобальным (id сообщения), а клиенту нужен свой pts на каждого
   пользователя без дыр** (`db.user_pts`, `db.get_user_pts/alloc_user_pts`).
   Как только на сервере есть хоть одно чужое сообщение (другие юзеры, группы,
   сервисные сообщения), pts второго аккаунта «перепрыгивал» -> Android считал,
   что пропустил апдейты, откладывал сообщение в очередь; а при локальном
   pts == 0 на `getDifference` отвечал `updates.getState` и **выкидывал само
   сообщение**. Теперь: `updates.getState`, `getDifference`, `sendMessage`,
   `readHistory`, `deleteHistory` и `sync_updates` (группы/каналы-сервисные)
   нумеруют апдейты per-user; получатель и другие устройства отправителя
   получают тот же pts, что и RPC-ответ. Стартовое значение pts никогда не 0
   и не меньше уже выданных старых pts (старые клиенты не «зависнут»).
2. **DM получателю: `updateShortMessage` -> полный `updates` с
   `updateNewMessage` + оба `users`.** Короткая форма не применяется, если
   клиент не знает отправителя (свежий второй аккаунт) — он молча уходит в
   getDifference.
3. **`read_inbox_max_id` = top_message (ошибка `read_max_id or last_message_id`)**
   в `getDialogs`/`getPeerDialogs`/`getPinnedDialogs`: сервер говорил, что
   самое новое входящее УЖЕ прочитано -> нет уведомления/звука/бейджа. Теперь
   `db.get_effective_read_max_id` (read_state или последнее своё сообщение в
   диалоге), непрочитанные считаются от него же.
4. `BufferedStream.read`: `reader.read(n)` мог вернуть меньше `n` байт ->
   пакет >1 TCP-сегмента обрезался, obfuscated-поток рассинхронизировался и
   соединение молча «умирало». Заменено на `readexactly`.
5. `push_to_users`: таймаут 5 с на отправку (зависший сокет не блокирует
   ответ отправителю) + диагностика в логе:
   `connection registered: auth_key_id=... user_id=...` и
   `push updates -> user N: live_conns=... delivered=...` либо
   `NO live connection` — по этим строкам сразу видно, подключён ли второй
   аккаунт в момент отправки.
6. Сообщение самому себе больше не дублируется на другие сессии.

## Если всё равно тихо

- В логе сервера при отправке ищи строку `push updates -> user <id второго
  аккаунта>`. `NO live connection` = второй аккаунт в этот момент не держит
  соединение (Android усыпил его / приложение свёрнуто): сообщение сохранено
  и появится при следующем getDifference/перезапуске, но не «вживую».
- Системные уведомления при свёрнутом приложении без FCM Android показывает
  только с включённым «Фоновым соединением»/Keep-Alive service
  (Настройки -> Уведомления и звуки). Сервер FCM-пуши не шлёт.

---

# Что изменено (слой 223, Search / Full update state / full sync)

Правки внесены в `velkryn/db.py`, `velkryn/__main__.py`. Проверено
статически (`ast.parse`/`py_compile`) плюс отдельный прогон новых функций
`db.py` вживую (создание юзеров, отправка сообщений, поиск с LIKE-
экранированием `%`/`_`, глобальный поиск, read-state/unread_count) —
живого прогона через настоящий клиент здесь по-прежнему нет (нет сети).

## 1. Search (`messages.search` / `messages.searchGlobal` / `messages.getSearchCounters`)

Раньше все три хендлера были заглушками, всегда возвращавшими пустой
результат вне зависимости от `q`/`filter`.

- `db.search_messages(user_id, peer_kind, peer_id, query, from_id, min_date,
  max_date, offset_id, add_offset, limit, min_id, max_id)` — переиспользует
  ту же оконную пагинацию, что и `_fetch_history_window` (как в
  `getHistory`), плюс `text LIKE` (с экранированием `%`/`_`/`\`),
  `from_id`, диапазон дат. Служебные сообщения (`action_type IS NOT
  NULL`) в поиск не попадают.
- `db.count_search_messages(...)` — тот же фильтр без пагинации, для
  `messages.messagesSlice.count` и `messages.getSearchCounters`.
- `db.search_messages_global(user_id, query, limit, only_chat_ids,
  only_user_ids)` — то же самое сразу по всем приватным чатам и
  чатам/каналам, где юзер состоит; `only_*` — для
  `groups_only`/`broadcasts_only`/`users_only`.
- `messages.search` — резолвит `peer` (та же `resolve_input_peer`, что и у
  `getHistory`), поддерживает `inputMessagesFilterEmpty` (обычный
  текстовый поиск) и `inputMessagesFilterMyMentions` (приближение —
  поиск по `@username` самого юзера, т.к. отдельной таблицы
  entities/mentions нет); остальные `MessagesFilter` (photos/video/
  document/gif/voice/...) честно возвращают пусто — медиа в БД не
  хранится, выдавать текстовое сообщение за фото было бы хуже, чем
  вернуть пустой список. Ответ — `messages.messagesSlice` с реальным
  `count`.
- `messages.searchGlobal` — то же самое по всем диалогам сразу, с учётом
  `groups_only`/`broadcasts_only`/`users_only`; пагинация по
  `offset_rate`/`offset_peer` не реализована (см. докстринг
  `search_messages_global`) — отдаётся просто самые свежие `limit`
  совпадений, этого достаточно для обычного «найти то сообщение».
- `messages.getSearchCounters` — считает реальные счётчики через
  `count_search_messages` для тех же двух поддерживаемых фильтров, для
  остальных — `0` (как и раньше, но теперь честно, а не всегда).
- `messages.getSearchResultsPositions` не трогался (остался пустой
  заглушкой) — это второстепенная фича прыжков по календарю, не то, что
  просили в первую очередь.

## 2. Full update state (`updates.getState`, плюс синхронизация read-state)

`unread_count` в `updates.getState`/`updates.getDifference` был всегда
захардкожен в `0`, потому что `messages.readHistory`/
`channels.readHistory` были no-op'ами, ничего не сохранявшими.

- Новая таблица `read_state` (`user_id, peer_kind, peer_id ->
  read_max_id`), водяной знак только вперёд (как `dialog_state.
  cleared_up_to`).
- `db.mark_history_read/get_read_max_id/get_unread_count/
  get_total_unread_count`.
- `messages.readHistory`/`channels.readHistory` теперь реально
  сохраняют `max_id` (или top message, если `max_id` не передан),
  возвращают настоящий `pts_count` (разницу непрочитанных до/после) и
  шлют `updateReadHistoryInbox`/`updateReadChannelInbox` **на другие
  сессии этого же аккаунта** (`push_to_users({me.id}, ..., exclude_
  client=client)`) — раньше второе устройство того же юзера не узнавало,
  что где-то отметили прочитанным.
- `updates.getState`/`updates.getDifference` — `unread_count` теперь
  реальный (`db.get_total_unread_count`).
- `messages.getDialogs`/`messages.getPeerDialogs` — `unread_count` и
  `read_inbox_max_id` каждого диалога тоже больше не захардкожены в
  `0`/`top_message`, а берутся из того же `read_state`
  (`messages.getPinnedDialogs` не трогался — не было явно запрошено).

## 3. Full synchronization

`updates.getDifference`/`updates.getChannelDifference` уже были
реализованы предыдущим проходом (см. секцию ниже) как приближение
«полный снепшот вместо точного event-log diff по pts» — это
осознанный трейд-офф, а не заглушка: настоящего пер-событийного
update-лога (с pts, который бы рос строго на `pts_count` без пропусков)
в проекте нет и не добавлялся (это отдельная, гораздо более крупная
переделка всех ~28 хендлеров, которые эмиттят обновления). Изменение
здесь — только то, что `state.unread_count` в `updates.getDifference`
теперь синхронизирован с тем же `get_total_unread_count`, что и
`updates.getState`, а не отдельный захардкоженный `0`.

## Не сделано / известные ограничения (в дополнение к разделу ниже)

- `messages.searchGlobal` — без честной постраничной навигации
  (`offset_rate`/`offset_peer`/`offset_id` игнорируются), см. выше.
- `messages.getSearchResultsPositions` — по-прежнему заглушка.
- Настоящего qts-стрима апдейтов как не было, так и нет — `qts` везде
  `0` (см. пункт 3).

---



Правки внесены в `velkryn/server.py`, `velkryn/db.py`, `velkryn/__main__.py`.
Всё проверено на синтаксис (`ast.parse`/`compile`) и на реальном
рантайме БД (`db.py` прогнан изолированно: создание юзеров, канала,
выдача/снятие прав, конверсия в гигагруппу, сессии). `__main__.py`/
`server.py` статически провалидированы построчно (сверка каждого нового
TL-конструктора с реальной схемой в `tl/generated/api_tl.py` для слоя 223);
живой прогон через настоящий Android-клиент здесь невозможен — сети нет,
так что перед раскаткой на прод сделай хотя бы один ручной прогон через
Telethon-тесты в корне репозитория (`telethon_channels_test.py`,
`group_chat_test_new.py`).

## 1. Синхронизация между клиентами (server.py)

Раньше `Server.clients` объявлялся, но никогда не заполнялся — апдейты
(`updates`) от любого действия возвращались только тому клиенту, который
сделал запрос. Второе устройство того же аккаунта и остальные участники
чата/канала не получали ничего, пока сами не дёргали `getDifference`.

- `Client.register_client/unregister_client` — живой реестр подключений
  по `auth_key_id`, обновляется на каждое входящее сообщение и очищается
  при дисконнекте.
- `Server.push_to_users(user_ids, payload, exclude_client)` — рассылает
  TL-объект всем текущим сессиям указанных юзеров (кроме инициатора).
- `db.get_sessions_for_user()` — все `auth_key_id` конкретного юзера.
- В `__main__.py`: `sync_updates()` — обёртка над старым `build_updates()`,
  которая теперь ещё и реально пушит апдейт всем причастным. Все ~28
  вызовов `build_updates` в файле заменены на неё.
- Приватные 1:1 сообщения (`messages.sendMessage`, ветка без chat/channel)
  раньше **вообще не долетали** до получателя — чинил отдельно
  (`updateShortMessage` получателю + `updateNewMessage` другим сессиям
  отправителя).

## 2. Права администраторов (channels + группы)

- `chat_participants.admin_rights` (JSON) + `.rank` — полная матрица прав
  ChatAdminRights вместо булевого `is_admin`. `is_admin` оставлен как
  производное поле для быстрых проверок.
- `db.set_participant_admin_rights/get_participant_admin_rights`.
- `channels.editAdmin` — хранит и возвращает реальные права, шлёт
  `updateChannelParticipant` всем участникам; `add_admins` может выдавать
  только создатель; редактировать самого создателя нельзя.
- `channels.editBanned` — то же самое для банов/ограничений конкретного
  участника, плюс правильный `prev_participant`/`new_participant`.
- `messages.editChatAdmin` (обычные группы, там в реальном API только
  bool `is_admin`, без матрицы) — теперь реально пушит
  `updateChatParticipantAdmin`, раньше просто возвращал `boolTrue` в
  пустоту.
- `to_tl_channel`/`to_tl_chat`/`to_tl_channel_participant`/
  `to_tl_chat_participants` показывают реальные права/rank, а не
  захардкоженное «все права всем админам».

## 3. ChannelType / настройки канала

- `chats.default_banned_rights`, `.gigagroup`, `.forum`,
  `.hidden_prehistory`, `.slowmode_seconds`, `.signatures_enabled` —
  новые колонки (с миграцией для существующей БД).
- Новые хендлеры: `channels.convertToGigagroup`,
  `messages.editChatDefaultBannedRights`, `channels.toggleForum`,
  `channels.toggleSlowMode`, `channels.togglePreHistoryHidden`
  (`channels.toggleSignatures` теперь реально сохраняет флаг, раньше был
  no-op).
- `messages.sendMessage` теперь реально проверяет
  `default_banned_rights`/личный бан на `send_messages` для чатов и
  каналов (не только `kind == "broadcast"` как раньше) — то есть гигагруппа
  после конвертации реально блокирует обычных участников от постинга.

## Не сделано / известные ограничения

- `channels.toggleJoinToSend` / `toggleJoinRequest` — не добавлены (нет
  под них колонок в БД), TL-поля `join_to_send`/`join_request` в
  `to_tl_channel` всегда `False`.
- `updateChannelParticipant`/`updateChatDefaultBannedRights` используют
  `qts`/`version` best-effort (через `bump_chat_pts`/`chats.version`) —
  отдельного правильного qts-стрима апдейтов (`updates.getState`) в
  проекте как не было, так и нет; для реальной параллельной работы
  нескольких устройств этого обычно достаточно (пуш приходит сразу), но
  `updates.getDifference`/`getChannelDifference` полным источником
  правды по-прежнему не являются.
- `channels.deleteChannel` шлёт только best-effort `updateChannel`
  (в схеме нет отдельного "канал удалён" апдейта) — другие устройства
  поймут, что канал исчез, при следующем обращении к нему.
- Живого теста на настоящем Android-клиенте (слой 223) не было — только
  статическая проверка + прогон бизнес-логики БД.

---

# `ValueError: Data must not be empty` в `Client.decrypt` (Termux)

Клиент прислал кадр, где после `auth_key_id` нет ни `msg_key`, ни шифротекста
(`EncryptedMessage(msg_key=b'', encrypted_data=b'')`) - зонд или оборванный сокет.
`tgcrypto.ige256_decrypt` на пустых данных падает, `worker` писал длинный traceback.
Теперь такой пакет отбрасывается с коротким предупреждением в трёх местах:
- `read_message` - неполный `msg_key` превращается в явно пустое сообщение;
- `recv` - проверка длины `msg_key`/шифротекста до поиска ключа;
- `decrypt` - дублирующая проверка и `try/except ValueError` вокруг `tgcrypto`.
Соединение при этом не рвётся.

ВАЖНО: в traceback номера строк (recv 755, decrypt 916) не совпадают с этим архивом
(защита от пустых пакетов в `recv` уже была). Значит, на телефоне запущена старая копия
`server.py` - распакуй архив поверх целиком, а не частично.

# Исправление: владелец не мог отвечать в Директе (PEER_ID_INVALID / CHANNEL_INVALID)
Клиент присылал для скрытой группы-компаньона Директа устаревший `access_hash`, и сервер отвергал все запросы к ней
(`getSavedHistory`, `getFullChannel`, `getHistory` и т.д.).
- Для компаньона (monoforum) `access_hash` больше не проверяется (`resolve_input_peer`, `resolve_input_channel`): доступ и так
  определяется `monoforum.is_admin()/can_write()`.
- `channels.readHistory` для компаньона: раньше всегда `CHANNEL_INVALID` (у него нет участников); теперь работает и для
  админа, и для подписчика (`monoforum.mark_user_read`).
- Тесты: 5 новых проверок в `tools/test_monoforum_smoke.py` (36/36).

## messages.* для media (2026-10-27)

- **Фикс из TODO**: старый конструктор `messages.uploadMedia` (0x519BC2B1, без flags) теперь распознаётся
  (`messages.uploadMedia_legacy` в `tl/generated/__init__.py`) и обрабатывается тем же хендлером, что и новый.
- **messages.editMessage**: правка текста, подписи (caption), entities и замена медиа
  (inputMediaUploadedPhoto/Document, inputMediaPhoto/Document и т.д.). Проверки: автор/админ канала,
  MESSAGE_NOT_MODIFIED, MESSAGE_EMPTY, MEDIA_PREV_INVALID, MEDIA_NEW_INVALID. Рассылаются
  `updateEditMessage` / `updateEditChannelMessage` (с pts), копия поста в группе обсуждения обновляется.
  Остановка опроса по-прежнему в polls.py (там же fallback на новый код). В БД добавлена колонка `edit_date`,
  она отдаётся в `message.edit_date`.
- **messages.getMessageEditData** — `caption=true`, если у сообщения есть медиа.
- **messages.getDocumentByHash** — поиск документа по sha256/size/mime (иначе `documentEmpty`).
- **messages.searchSentMedia** — поиск по своим отправленным медиа (с фильтрами MessagesFilter).
- **messages.getWebPagePreview** — `messages.webPagePreview` с `messageMediaEmpty` (превью ссылок не строятся).
- **messages.getExtendedMedia** — пустой `updates` (платное медиа не поддерживается).
- **messages.getSplitRanges** — пустой список.
- **messages.uploadEncryptedFile** — `encryptedFileEmpty` (секретные чаты не поддерживаются).
- **messages.getEmojiURL**, **getEmojiGroups / getEmojiStatusGroups / getEmojiProfilePhotoGroups /
  getEmojiStickerGroups** — минимальные ответы (пустые группы).

## Папки, chatlists, stats, boosts, smsjobs, fragment (2026-10-28)

Реализованы все 32 метода: `chatlists` 11/11, `stats` 7/7, `smsjobs` 7/7, `premium` 5/5, `folders` + `fragment` 2/2.
Тест: `DISABLE_HR=1 python3 tools/test_chatlists_stats_smoke.py` (62/62).

- **`velkryn/methods/chatlists/chatlists.py`** - папки диалогов и общие папки.
  - Раньше `messages.getDialogFilters` была заглушкой (пустой vector, а слой 222 ждёт `messages.dialogFilters`); заглушку
    из `__main__` убрал. Теперь есть настоящие `getDialogFilters` / `updateDialogFilter` / `updateDialogFiltersOrder`
    (без них chatlists не на чем строить), с push `updateDialogFilter` / `updateDialogFilterOrder` на другие устройства.
  - `chatlists.*`: export/edit/delete/getExportedInvites, check/joinChatlistInvite, getChatlistUpdates,
    joinChatlistUpdates, hideChatlistUpdates, getLeaveChatlistSuggestions, leaveChatlist. Ссылка: `https://t.me/addlist/<slug>`.
    Обновления папки = пиры приглашения, которых нет в `known` (запоминается при вступлении/скрытии) и в которых ты не состоишь.
    Делиться можно только чатами, где ты админ или у них есть username. Чаты с заявками на вступление пропускаются.
  - `folders.editPeerFolders`: 0 = основной список, 1 = архив (таблица `peer_folders`, пуш `updateFolderPeers`).
    `messages.getDialogs` пока не учитывает `folder_id` - архив только хранится.
  - Таблицы: `dialog_filters`, `chatlist_invites`, `chatlist_joined`, `peer_folders`.
- **`velkryn/methods/stats/stats_boosts.py`**
  - `stats.*`: графики считаются из реальных данных (даты вступлений, сообщения, просмотры историй). Просмотры/репосты
    постов, источники трафика, языки, mute-rate сервер не хранит - нули/пустые графики. Async-графов нет:
    `loadAsyncGraph` отвечает `statsGraphError`. Публичных репостов нет (`count=0`).
  - `premium.*` (бусты): премиум-аккаунтов в проекте нет, поэтому у каждого 4 слота; буст живёт 90 дней, перенос слота на другой
    канал даёт кулдаун 7 дней (`FLOOD_WAIT_x`). Уровни канала - по порогам Telegram.
  - `smsjobs.*`: вся логика участия (join/leave/settings/status) работает, но SMS-провайдера нет - задания не создаются сами;
    их можно вставить в таблицу `sms_jobs`, тогда их отдают `getSmsJob`/`finishJob`.
  - `fragment.getCollectibleInfo`: данные берутся из таблицы `collectibles` (заполняется админом), иначе `COLLECTIBLE_NOT_FOUND`.
- Вложенные `{"_": ...}` словари в ответах оборачиваются в TL (`chatlists.deep`): `TL.from_dict` считает флаги только на верхнем уровне.

# help.*: реализованы оставшиеся методы
Модуль `velkryn/methods/help/help_ext.py`: getAppUpdate (noAppUpdate), getSupport (`VELKRYN_SUPPORT_USER_ID`/`VELKRYN_SUPPORT_USERNAME`), getSupportName, setBotUpdatesStatus,
getCdnConfig (пусто), getRecentMeUrls (пусто), acceptTermsOfService, getDeepLinkInfo (empty), getPassportConfig, getUserInfo/editUserInfo (правка только для id из `VELKRYN_HELP_ADMINS`),
hidePromoData, dismissSuggestion, getTimezonesList. Теперь реализованы все 25 методов help.*.

# messages.*: ещё 31 метод (`velkryn/methods/messages/messages_ext.py`)
Тест: `DISABLE_HR=1 python3 tools/test_messages_ext_smoke.py` (74/74).

- **Чтение:** `getMessages`, `getChats`, `getCommonChats` (+ `common_chats_count` в userFull), `getMessagesViews` (просмотры/пересылки/replies
  у постов каналов, `views`/`forwards` теперь в самих сообщениях), `receivedMessages` (облачные чаты — пустой список, как у Telegram).
- **forwardMessages:** настоящий `fwd_from` (таблица `msg_fwd`), `drop_author`, `drop_media_captions`, альбомы сохраняют группировку,
  повтор с тем же `random_id` не дублирует, проверка прав отправки, `CHAT_FORWARDS_RESTRICTED`, пересылка поста канала ссылается на канал.
- **Закрепы:** `updatePinnedMessage` (в т.ч. `pm_oneside`, сервисное «закрепил сообщение» с reply), `unpinAllMessages`.
  Флаг `pinned` в сообщениях, `pinned_msg_id` в chatFull/channelFull, `messages.search` с `inputMessagesFilterPinned`.
- **Черновики и метки:** `saveDraft`, `clearAllDrafts`, `getAllDrafts` (раньше пустой), `markDialogUnread`, `getDialogUnreadMarks`;
  в `dialog` теперь `draft`, `unread_mark`, `unread_mentions_count`.
- **Упоминания:** `getUnreadMentions`, `readMentions`, `readMessageContents` (упоминание = @username, mention-entity или ответ на твоё сообщение).
- **Защита контента:** `toggleNoForwards` (только владелец; флаг `noforwards` в чате и сообщениях).
- **Жалобы:** `hidePeerSettingsBar`, `reportSpam`, `report` (двухшаговый: выбор причины → комментарий → `reportResultReported`).
- **Прочтения:** `getOutboxReadDate`, `getMessageReadParticipants` (даты пишутся в `read_log` через обёртку над `db.mark_history_read`;
  для прочтений до обновления берётся дата сообщения).
- **Прочее:** `getSearchResultsCalendar`, `sendScreenshotNotification`.
- **Ссылки-приглашения:** `getExportedChatInvites`, `getExportedChatInvite`, `editExportedChatInvite` (отзыв, срок, лимит, название),
  `deleteExportedChatInvite`, `deleteRevokedExportedChatInvites`, `getAdminsWithInvites`. `exportChatInvite` теперь создаёт отдельные
  ссылки, если указаны `expire_date`/`usage_limit`/`request_needed`/`title`; `checkChatInvite`/`importChatInvite` учитывают срок, лимит
  (`USERS_TOO_MUCH`) и заявки (`INVITE_REQUEST_SENT`). Постоянная ссылка = `permanent=1`.
- Новые таблицы: `msg_pins`, `msg_fwd`, `msg_views`, `drafts`, `dialog_unread`, `mention_reads`, `read_log`, `msg_reports`,
  `peer_bar_hidden`, `chat_flags` + колонки в `chat_invites` (title, expire_date, usage_limit, request_needed, permanent).
- Не сделано (нужна отдельная инфраструктура): `setHistoryTTL`/`setDefaultHistoryTTL` (нет авто-удаления), отложенные сообщения,
  быстрые ответы, боты/инлайн/WebView, секретные чаты, форум-топики, переводы, sponsored.

---

# phone.*: звонки 1:1 (аудио и видео)

Модули `velkryn/methods/phone/calls.py` и `velkryn/turn.py`, тесты `tools/tests/test_calls_smoke.py` (160 проверок) и `tools/tests/test_turn_webrtc_chromium.py` (8).
Запуск: `DISABLE_HR=1 python3 tools/tests/test_calls_smoke.py`. Таблица `phone_calls` создаётся и дополняется сама (`db.init_db`, старые базы мигрируются).

## Методы
`phone.requestCall`, `receivedCall`, `acceptCall`, `confirmCall`, `discardCall`, `sendSignalingData`, `setCallRating`, `saveCallDebug`, `saveCallLog`, `getCallConfig`.
- Поток по https://core.telegram.org/api/end-to-end/voice-calls: `requestCall(g_a_hash)` -> callee получает `phoneCallRequested` (на всех устройствах); `receivedCall` -> caller видит «звонит»; `acceptCall(g_b)` -> caller получает `phoneCallAccepted`, **остальные устройства получателя получают `phoneCallDiscarded`**; `confirmCall(g_a, fingerprint)` -> оба получают `phoneCall` с `connections`; `discardCall` -> оба получают `phoneCallDiscarded`.
- Ключ DH договаривают клиенты, сервер проверяет `sha256(g_a) == g_a_hash`, диапазон `g_a`/`g_b`, пересечение `min_layer..max_layer`. При общих версиях библиотеки сервер предпочитает libtgvoip (`VELKRYN_CALLS_PREFER_VERSIONS`, по умолчанию `2.4.4,2.7.7`), `p2p_allowed` = приватность `PhoneP2P` обеих сторон и `udp_p2p` в согласованном протоколе.
- **Видео**: флаг `video` проходит через все `phoneCall*` и `messageActionPhoneCall`, `video_calls_available` включён. Сам поток обрабатывает библиотека клиента, сервер его ретранслирует.
- **Несколько устройств**: после `acceptCall` управлять звонком (`confirmCall`, `discardCall`, `sendSignalingData`) может только устройство, которое звонило / приняло звонок; с другого устройства того же аккаунта - `CALL_PEER_INVALID`. Если два устройства приняли одновременно, второе получает `CALL_ALREADY_ACCEPTED`. Пока звонок звонит, отклонить его можно с любого устройства.
- **getDifference**: клиент, переподключившийся во время звонка, получает `updatePhoneCall` (входящий звонок / принятый, но не подтверждённый) в `other_updates`.
- Занято: у вызываемого уже идёт звонок -> `phoneCallDiscarded` (busy). Новый звонок завершает зависшие старые звонки звонящего. Защита от флуда: не больше 8 звонков в минуту -> `FLOOD_WAIT_x`.
- Формулировки в истории как в приложении: звонящий отменил -> «пропущенный»; получатель сбросил до ответа -> «отклонён». Длительность ограничена тем, что видел сервер.
- Таймеры: без ответа 60 с -> missed, без `confirmCall` 45 с после accept -> disconnect; «уборщик» (каждые 15 с и при старте) закрывает звонки, пережившие рестарт сервера, и «активные» звонки старше 6 ч.
- Ошибки: `USER_ID_INVALID`, `USER_IS_BLOCKED`, `USER_PRIVACY_RESTRICTED`, `FLOOD_WAIT_x`, `CALL_PEER_INVALID`, `CALL_ALREADY_ACCEPTED`, `CALL_ALREADY_DECLINED`, `CALL_PROTOCOL_FLAGS_INVALID`, `CALL_PROTOCOL_LAYER_INVALID`, `DH_G_A_INVALID`, `DH_G_B_INVALID`, `RATING_INVALID`, `DATA_INVALID`.
- Звонок оставляет в личном чате сервисное сообщение `messageActionPhoneCall` (пропущенный / отклонённый / длительность / видео) у обоих.

## UDP-реле (reflector)
`phoneCall.connections` указывает на `VELKRYN_PUBLIC_IP:VELKRYN_CALLS_UDP_PORT` (по умолчанию 4440/udp - откройте порт).
- Пакеты маршрутизируются по первым 12 байтам 16-байтного `peer_tag` (tgcalls заменяет последние 4 байта случайным значением клиента, libtgvoip не меняет тег).
- Пакеты, адресованные самому реле (после тега `0xFFFFFFFF` x3), не пересылаются; ping (`0xFFFFFFFE` + int64) получает ответ `udpReflector.selfInfo` (`0xC01572C7`: date, query_id, my_ip, my_port).
- Чужие теги отбрасываются, размер пакета <= 2048 байт, лимит 1500 пакетов/с на звонок, не больше 4 адресов на звонок, после завершения звонка тег удаляется.
- **Проверено только тестами** (в том числе через настоящие UDP-сокеты), живой клиент Telegram (libtgvoip/tgcalls) мной не запускался. Формат ping/ответа восстановлен по константам исходников libtgvoip и описанию протокола; дословный код `SendUdpPing` достать не удалось. Если у настоящего клиента звонок не соединяется, начинать нужно с этого места.

## Не сделано
Групповые и конференц-звонки, TCP/TLS-транспорты (reflector и TURN), IPv6-релей.


---

# Видеозвонки: исправления и STUN/TURN

Раньше флаг `video` просто проходил через все `phoneCall*`, но настоящее видео в клиентах (tgcalls >= 2.7.7) строится на WebRTC, и сервер для этого ничего не давал.
Тесты: `DISABLE_HR=1 python3 tools/tests/test_calls_smoke.py` (160/160) и `python3 tools/tests/test_turn_webrtc_chromium.py` (8/8, нужен Playwright + Chromium, иначе пропускается).

## Что было неправильно
- **Выбор версии библиотеки.** `negotiate()` оставлял несколько общих версий и при общей `2.4.4` (libtgvoip, **только аудио**) выбирал её, в том числе для видеозвонка. Клиенты берут первую версию списка, поэтому видео не запускалось бы. Теперь:
  - в ответе всегда **одна** версия, обе стороны запускают одно и то же;
  - для видеозвонка берутся только версии `>= 2.7.7` (самая новая общая; сравнение числовое, `11.0.0 > 9.0.0`), `VELKRYN_CALLS_PREFER_VIDEO_VERSIONS` задаёт свой порядок;
  - если у собеседника нет ни одной видео-версии, звонок идёт как аудио (`2.4.4`), а не ломается;
  - для аудио остаётся прежнее предпочтение `VELKRYN_CALLS_PREFER_VERSIONS` (`2.4.4,2.7.7`), затем самая новая;
  - нет ни одной общей версии -> `CALL_PROTOCOL_LAYER_INVALID` (раньше молча отдавался список callee, с которым caller всё равно не мог работать).
- **Не было STUN/TURN.** В `phoneCall.connections` был только UDP-reflector в формате libtgvoip. WebRTC-библиотеки строят соединение через ICE: им нужен STUN (узнать внешний адрес, прямое соединение через NAT) и TURN (релей, когда прямого нет).
- Флаки в тесте длительности (`1..2 с` при реальных 3 с).

## Новое: `velkryn/turn.py` (STUN + TURN по RFC 5389 / RFC 5766, UDP)
- STUN Binding; TURN Allocate / Refresh (lifetime 0 = удалить) / CreatePermission / ChannelBind / Send и Data indication / ChannelData в обе стороны.
- Long-term credentials (MD5-ключ, HMAC-SHA1 MESSAGE-INTEGRITY), FINGERPRINT, stateless nonce со сроком (438), повтор Allocate с тем же transaction id даёт тот же ответ.
- Ошибки: 400, 401, 403, 420 (+UNKNOWN-ATTRIBUTES), 437, 438, 440, 441, 442, 486, 508.
- `phoneCall.connections` теперь содержит `phoneConnectionWebrtc(turn, stun)` рядом с reflector, **если выбранная версия WebRTC-based** (для чистого libtgvoip не добавляется).
- Учётные данные: логин `<call_id>:<user_id>`, пароль = HMAC от логина серверным секретом. У каждого участника свои, действуют только пока звонок `active`. Секрет хранится в таблице `calls_meta` (звонок переживает рестарт сервера), либо `VELKRYN_CALLS_TURN_SECRET`.
- При завершении звонка все его аллокации закрываются, порты освобождаются; старые логин/пароль отклоняются (401).
- Два релейных адреса этого сервера общаются напрямую внутри процесса (не нужен hairpin через публичный IP).
- Защита: пиры в loopback/private/link-local/multicast запрещены, если сервер сам не на таком адресе (LAN/разработка) или не задано `VELKRYN_CALLS_TURN_ALLOW_PRIVATE=1`; не больше 4 аллокаций на пользователя; лимит размера (2048) и скорости (3000 пак/с) на аллокацию; лимит неаутентифицированных запросов (10/с с адреса).
- Сигналинг `phone.sendSignalingData`: не больше 200/с (всплеск 400) на звонок, дальше `FLOOD_WAIT_1`.

## Настройка (нужно открыть порты!)
| переменная | по умолчанию | смысл |
|---|---|---|
| `VELKRYN_PUBLIC_IP` | `127.0.0.1` | **обязательно** внешний адрес сервера; при `127.0.0.1` в логе предупреждение, звонки работают только на этой машине |
| `VELKRYN_CALLS_TURN_PORT` | `3478` | порт STUN/TURN (udp); `0` - выключить |
| `VELKRYN_CALLS_TURN_PORTS` | `49152-50175` | диапазон релейных портов (udp) |
| `VELKRYN_CALLS_UDP_PORT` | `4440` | порт reflector (udp) |
| `VELKRYN_CALLS_PREFER_VIDEO_VERSIONS` | пусто | порядок версий для видео |
| `VELKRYN_CALLS_TURN_SECRET`, `VELKRYN_CALLS_TURN_REALM`, `VELKRYN_CALLS_TURN_ALLOW_PRIVATE` | | см. выше |

## Что проверено и чем
- **Настоящим libwebrtc** (headless Chromium, то же ICE-ядро, на котором стоит tgcalls): два пира, только relay-кандидаты (`iceTransportPolicy: relay`), живой видеотрек + data channel. Оба `connected`, пара `relay/relay`, кадры декодируются на приёмной стороне, при закрытии аллокации освобождаются.
- **Сквозной тест**: `requestCall(video)` -> `acceptCall` -> `confirmCall`, логин/пароль берутся из настоящего `phoneCall.connections` каждого участника и подаются в тот же libwebrtc-тест.
- Весь протокол STUN/TURN (все ошибки, повторы, каналы, права, квоты, жизненный цикл звонка) - через реальные UDP-сокеты.

## Чего проверить нельзя
Настоящий клиент Telegram (tdesktop/Android/iOS) здесь не запускался. Поэтому **не проверено**: (1) формат «сырого» reflector для libtgvoip/ReflectorPort (см. выше, восстановлен по константам); (2) то, как конкретная версия tgcalls выбирает между reflector и TURN (оба предложены, клиент выберет сам). Если у реального клиента видео не идёт, начинать с этих двух мест и с проброса портов/`VELKRYN_PUBLIC_IP`.

---

# Звонки: камера в аудиозвонке у второго собеседника, «Недавние звонки» -> видео

- **Флаг `video` в истории звонков** (`messageActionPhoneCall`): теперь берётся из самой записи звонка (`phone_calls.video`), а не только из JSON сервисного сообщения. Старые записи видеозвонков без флага исправляются при старте (`init_tables`) и на лету. Из «Недавних звонков» клиент перезванивает тем же типом, что записан в этом флаге.
- **`phone.sendSignalingData`** больше не привязан к устройству (раньше `CALL_PEER_INVALID`, если ключ устройства не совпал). Включение камеры посреди звонка согласуется только через этот метод, и тихий отказ для одной стороны выглядел как «кнопка камеры не реагирует». Права проверяются как раньше: `access_hash` и участие в звонке.
- Аудиозвонок и так получает видео-способную библиотеку, если она общая (`pick_version`), - это не менялось.
- Не проверено настоящим клиентом Telegram (здесь его нет). Если после этого камера всё ещё мертва, смотреть в логе, какую `library_versions` получил звонок, и что клиенты шлют в `sendSignalingData`.


## Групповые звонки и конференции (velkryn/methods/phone/groupcalls.py)

Новый модуль, подключён в `db.init_db` (таблицы) и `__main__` (регистрация, `action_tl`, флаги чатов).

* **Групповые звонки / голосовые чаты** в группах, супергруппах и каналах: `phone.createGroupCall`, `joinGroupCall`,
  `leaveGroupCall`, `discardGroupCall`, `getGroupCall`, `getGroupParticipants`, `checkGroupCall`,
  `editGroupCallParticipant` (mute, громкость — для админа общая, для остальных локальная, поднятая рука, видео),
  `editGroupCallTitle`, `toggleGroupCallSettings`, `toggleGroupCallRecord` (только состояние), `inviteToGroupCall`,
  `exportGroupCallInvite` (ссылки «слушать» / «говорить»), `getGroupCallJoinAs`, `saveDefaultGroupCallJoinAs`,
  `saveDefaultSendAs`, демонстрация экрана (`joinGroupCallPresentation` / `leaveGroupCallPresentation`),
  запланированные звонки (`schedule_date`, `startScheduledGroupCall`, `toggleGroupCallStartSubscription`),
  трансляции (`getGroupCallStreamChannels`, `getGroupCallStreamRtmpUrl`).
* **Чат внутри звонка**: `sendGroupCallMessage`, `deleteGroupCallMessages`, `deleteGroupCallParticipantMessages`,
  `sendGroupCallEncryptedMessage`, `getGroupCallStars` (всегда 0 — Stars на сервере нет).
* **Конференции** (E2E, без чата): `createConferenceCall`, `inviteConferenceCallParticipant` (приглашение —
  `messageActionConferenceCall` в личном чате), `declineConferenceCallInvite`, `deleteConferenceCallParticipants`,
  `sendConferenceCallBroadcast`, `getGroupCallChainBlocks`; вход по `inputGroupCall`, `inputGroupCallSlug`
  (`https://t.me/call/<slug>`) и `inputGroupCallInviteMessage`. Сервер хранит и рассылает только блоки блокчейна.
* Служебные сообщения в чате (`messageActionGroupCall` с длительностью, `...Scheduled`, `...InviteToGroupCall`),
  `call_active` / `call_not_empty` в `chat` / `channel`, `call` и `groupcall_default_join_as` в `chatFull` / `channelFull`.
* Зависшие участники (нет запросов `VELKRYN_GROUPCALL_PARTICIPANT_TIMEOUT`=600 с) вычищаются; пустая конференция завершается.
* Тест: `DISABLE_HR=1 python3 tools/tests/test_groupcalls_smoke.py` (98 проверок).

### Медиа групповых звонков (velkryn/sfu.py)

Свой SFU без сторонних WebRTC-библиотек: ICE-lite (STUN), DTLS 1.2 через системный `libssl` (ctypes), SRTP
(AES-CM + HMAC-SHA1-80, RFC 3711) на `cryptography`. `joinGroupCall` теперь отдаёт `updateGroupCallConnection` с
ufrag/pwd, фингерпринтом (`setup: active`, т.к. клиент `passive`), UDP-кандидатом и payload-типами (opus, VP8+rtx).
Клиент шлёт STUN → мы поднимаем DTLS (проверяем сертификат клиента по фингерпринту из join) → RTP каждого участника
расшифровывается, проверяется по заявленным SSRC и пере-шифровывается всем остальным. PLI/FIR пересылаются
отправителю видео, звук админ-замьюченных отбрасывается.

* Порт: `VELKRYN_GROUPCALL_UDP_PORT` (по умолчанию 4441/udp, 0 = выключить). **`VELKRYN_PUBLIC_IP` должен быть
  реальным адресом сервера** (не 127.0.0.1, если клиент на другом устройстве), порт должен быть открыт.
* Тест: `python3 tools/tests/test_sfu_smoke.py` (20 проверок: настоящий DTLS-хендшейк, SRTP, пересылка, ROC, PLI,
  подмена SSRC/подпись, неверный фингерпринт; KDF сверен с векторами RFC 3711).
* **Не проверено с настоящим клиентом Telegram.** Формат ответа (payload-types, hdrexts, `setup: active`) восстановлен по
  публичному формату tgcalls. Не сделано: transport-cc/REMB (отправители остаются на стартовом битрейте), NACK/RTX,
  пересылка SR/RR, выбор simulcast-слоя (пересылаются все), TCP, IPv6.
* Запись звонка и приём RTMP по-прежнему только хранят состояние/ключи.

## Подарки: настоящие модели / узоры / фоны
- `tools/download/gifts.py` теперь докачивает (без стирания каталога, уже скачанное пропускается) для каждого подарка с апгрейдом все модели и узоры (`getStarGiftUpgradeAttributes`, фолбэк `getStarGiftUpgradePreview`) и общий `backdrops.json` со всеми фонами; аукционные подарки больше не пропускаются.
- `tools/import_downloaded_assets.py --only gifts` кладёт их в БД (повторный запуск безопасен, догружает атрибуты у уже импортированных подарков).
- Сервер (`methods/payments/gifts.py`): `import_real_attrs`, `import_real_backdrops`; апгрейд берёт узоры конкретного подарка; когда есть настоящие фоны/подарки, автогенерируемые Lottie-модели/узоры/фоны и дефолтные подарки не создаются.

## Заглушки -> рабочий код (15)
1. langpack.getLanguages - реальный список языков (встроенные + файлы langpacks/)
2. langpack.getLanguages_72 - то же
3. langpack.getStrings - реальные строки (раньше возвращало KEY.upper()), нет ключа -> langPackStringDeleted
4. help.getCountriesList - 123 страны с кодами и шаблонами (раньше одна Швейцария) + hash/NotModified (velkryn/countries.py)
5. stories.getPeerMaxIDs - реальные RecentStory
6. stories.getAllReadPeerStories - реальные отметки прочтения (updateReadStories)
7. stories.getAlbums - настоящий hash и albumsNotModified
8. stories.toggleAllStoriesHidden - реально скрывает/показывает истории всех не-контактов
9. stories.activateStealthMode - реальный режим: просмотры не записываются 25 мин, past=true стирает просмотры за 5 мин, кулдаун 1 час
10. messages.getAvailableEffects - каталог эффектов в БД (velkryn/effects_db.py: add_effect), hash/NotModified
11. phone.getCallConfig - реальные параметры libtgvoip (+ VELKRYN_CALL_CONFIG)
12. messages.getDefaultHistoryTTL (резервная версия в __main__) - период по умолчанию 0, а не выдуманные 10
13. help.getDeepLinkInfo - VELKRYN_DEEPLINKS
14. help.getPromoData - VELKRYN_PENDING_SUGGESTIONS + учёт help.dismissSuggestion
15. account.getChannelRestrictedStatusEmojis - VELKRYN_RESTRICTED_STATUS_EMOJIS

## Заглушки -> рабочий код (ещё 7; больше настоящих заглушек в коде не осталось)
Проверка: все 755 методов схемы имеют обработчик; остались только упрощения вроде этих.
16. messages.getSponsoredMessages - реклама из БД (velkryn/sponsored_db.py: add_message), только для каналов
17. messages.viewSponsoredMessage - считает показы
18. messages.clickSponsoredMessage - считает клики
19. contacts.getSponsoredPeers - спонсируемые пиры из БД (add_peer), фильтр по запросу
20. account.getCollectibleEmojiStatuses - VELKRYN_COLLECTIBLE_STATUSES
21. invokeWithBusinessConnection - пропускает запрос, если бот подключён к этому connection_id (раньше всегда ошибка)

## Платные и «не поддерживаемые» функции -> рабочие
- messages.sendPaidReaction: списывает Stars (BALANCE_TOO_LOW при нехватке), 80% получает создатель канала, идемпотентность по random_id, приватность голоса; в сообщении появляются reactionPaid и top_reactors; в истории Stars - транзакция с флагом reaction.
- payments.sendStarGiftOffer / resolveStarGiftOffer: офферы на уникальные подарки (Stars замораживаются, владелец принимает/отклоняет, истёкшие возвращаются; сервисные сообщения правятся) - velkryn/methods/payments/gift_market.py.
- Аукционы подарков: gift_market.create_auction(gift_id, gifts_per_round, rounds, round_seconds, min_bid); ставки через inputInvoiceStarGiftAuctionBid (одна ставка на пользователя, можно повышать), раунды закрываются сами (лениво и фоновой задачей), победители получают подарок, остальным ставки возвращаются; getStarGiftAuctionState / getStarGiftActiveAuctions / getStarGiftAuctionAcquiredGifts - настоящие. Аукционные подарки нельзя купить напрямую.
- stories.sendStory / editStory сохраняют media_areas (геоточки, места), storyItem их отдаёт, stories.searchPosts с area ищет по месту (тот же venue_id или точка в радиусе 200 м).

## Системные аккаунты и коды входа
- velkryn/system_accounts.py: «Telegram» (777000, тел. +42777, verified, ваша аватарка), @BotFather (93372553), @PremiumBot (5314653481), @stickers (429000), @SpamBot (178220800); создаются при старте, у ботов есть команды и описание.
- Код входа всегда VELKRYN_LOGIN_CODE (11111). Запрос «в приложение» (auth.sendCode) - сообщение от «Telegram» (777000) аккаунту с этим номером; SMS / звонок (resendCode и т.п.) - ничего не делается. Войти как +42777 нельзя.
- В «Telegram» писать нельзя (CHAT_WRITE_FORBIDDEN). Боты отвечают на сообщения и /start: BotFather - /newbot (диалог имя -> username -> токен), /mybots, /token, /revoke, /cancel; PremiumBot - планы, /status, /redeem <код>; stickers - /mypacks, /delpack; SpamBot - статус аккаунта.
- Бейджи verified / support теперь берутся из users.verified / users.support.

## Аватарки системных аккаунтов
- velkryn/assets/: avatar_botfather.jpg, avatar_stickers.jpg, avatar_premium.jpg (кадр-превью) и avatar_premium.mp4 (h264, 480x480, 6 с); «Telegram» (777000) оставлен с прежней аватаркой (system_avatar.jpg - та же картинка, что systembot.png).
- system_accounts.py: таблица AVATARS (аккаунт -> картинка, видео, photo_id), apply_avatars() при каждом старте ставит аватарки BotFather / PremiumBot / stickers; повторный запуск ничего не дублирует. SpamBot без аватарки. Чтобы сменить картинку, положите новый файл и дайте ему НОВЫЙ photo_id (клиенты кэшируют по id).
- Видео-аватар PremiumBot: новая таблица user_photo_videos (photo_id -> mp4), db.set_photo_video / get_photo_video / photo_video_size. user.photo.has_video = True, у photo есть video_sizes (videoSize type "u"), а upload.getFile с inputPhotoFileLocation и thumb_size "u"/"v" отдаёт mp4 (video/mp4); обычные запросы аватарки получают статичную картинку.

## Криптография MTProto + подарки (исправления)
- server salt больше не 0: HMAC-SHA256(секрет, auth_key_id || окно 1ч), свой для каждого auth key, ротируется; `get_future_salts` отдаёт настоящие соли.
- Входящие кадры с неверной солью получают `bad_server_salt` (код 48) с новой солью (отключается `VELKRYN_ENFORCE_SALT=0` — только для оффлайн-тестов).
- DH: экспонента `a` свежая на каждое рукопожатие (`randbelow`), `g_a` в безопасном диапазоне; `g_b` проверяется (2^1984 < g_b < p-2^1984); сверяются nonce/server_nonce на всех шагах; секреты рукопожатия стираются после завершения.
- `msg_key` и sha1 клиентских данных сравниваются за постоянное время; `gen_safe_prime` возвращает проверенную пару (p, g=3).
- `privkey.asc` создаётся с правами 600.
- Подарки: `TypeError: 'NoneType' object is not subscriptable` в `_attr_tl` (выданные уникальные подарки ссылались на удалённые id атрибутов после переимпорта) — добавлен `attr_row` с запасным вариантом, переимпорт теперь переносит ссылки по имени атрибута.
- Новый тест: `tools/tests/test_handshake_smoke.py` (полное рукопожатие + соли).

## Верификатор чеков: Google Play Developer API и App Store Server API (`velkryn/store_verifiers.py`)
Раньше режим `VELKRYN_STORE_VERIFY=strict` ждал функцию `set_verifier()`, которой не было, и отклонял всё. Теперь она есть и подключается сама. Проверку делает магазин, а не клиент: сервер спрашивает Google / Apple по TLS, подлинность идёт оттуда. Не хватает только ваших ключей: они привязаны к вашему аккаунту Play Console / App Store Connect и выпустить их за вас нельзя.

**Google Play** (`VELKRYN_GOOGLE_SA_FILE` = JSON сервис-аккаунта или `VELKRYN_GOOGLE_SA_JSON`):
- OAuth2 по JWT RS256 (service account -> access token, кэшируется), `purchases.products.get`; для подписок (если это не разовый продукт) запасной вариант `purchases.subscriptionsv2.get`.
- Проверяется: HTTP 200 от Google, `purchaseState`=0 (не отменена и не в ожидании), совпадение `orderId` с присланным, тестовые покупки только при `VELKRYN_STORE_ALLOW_TEST=1`; у подписки - состояние ACTIVE / IN_GRACE_PERIOD / отменённая, но не истёкшая, продукт есть в `lineItems`.
- После выдачи покупки сервер делает `acknowledge` (иначе Google вернёт деньги через 3 дня); `VELKRYN_PLAY_CONSUME=1` - `consume` вместо него (клиент Telegram и сам делает consume, поэтому по умолчанию только acknowledge; «уже подтверждена» не ошибка).
- Возвраты: `VELKRYN_PLAY_VOIDED_INTERVAL=<сек>` опрашивает `voidedpurchases` и вызывает `refund_transaction` (Stars списываются, Premium отзывается, розыгрыш отменяется). Вручную: `Verifier.sync_voided(store_receipts)`.

**App Store** (`VELKRYN_APPLE_KEY_FILE` = `.p8`, `VELKRYN_APPLE_KEY_ID`, `VELKRYN_APPLE_ISSUER_ID`, `VELKRYN_APPSTORE_BUNDLES`):
- JWT ES256 (raw r||s), `GET /inApps/v1/transactions/{id}`; production, при «не найдено» и разрешённых тестах - sandbox (`VELKRYN_APPLE_ENV=production|sandbox|auto`).
- Проверяется: транзакция существует у Apple, совпадают `productId` и `bundleId`, нет `revocationDate` (возврат), подписка не истекла, sandbox только при `VELKRYN_STORE_ALLOW_TEST=1`. Работает для всех форматов чека (PKCS#7, JWS StoreKit 2, JSON): id транзакции берётся из разбора, а проверяется у Apple.
- Не сделано: приём App Store Server Notifications V2 (вебхук REFUND); возвраты Apple применяются вручную через `refund_transaction`.

Если задан хотя бы один набор ключей и `VELKRYN_STORE_VERIFY` не указан, режим сам становится `strict`. Ошибка Google / Apple (ключи, квота, сеть) - `RECEIPT_UNVERIFIED`, а не тихий успех. Хук `store_receipts.set_finalizer(fn)` вызывается после выдачи покупки.
Условия, без которых покупка не пройдёт: клиент собран под ваш `applicationId` / bundle id и опубликован в вашем Play Console / App Store Connect (хотя бы внутреннее тестирование), продукты заведены с id из `store_product` (`stars_topup_<N>`, ...), сервис-аккаунт приглашён в Play Console с правами «Просмотр финансовых данных» и «Управление заказами и подписками».
Тест: `python3 tools/tests/test_store_verifiers_unit.py` (35 проверок с подменой HTTP, настоящими ключами и подписью JWT).

## Истории каналов: зрители, реакции, скрытие, ссылки, альбомы (`__main__.py`, `stories.*`)
Истории канала хранятся под ключом `-channel_id`, и большинство методов уже умели с ним работать, но ещё 12 отвечали `PEER_ID_INVALID` или считали по чужому ключу. Теперь они понимают канал; «владелец» истории канала - создатель и админы с правом `post_stories` (`story_admin_ids`).
- `stories.getStoryViewsList` - для канала список зрителей видят админы, остальным `PEER_ID_INVALID`. Работают `q` (поиск по имени / username), `just_contacts`, `reactions_first`, `limit` ограничен 100; `count` считается после фильтров, `views_count` - общий.
- `stories.getStoriesViews` - раньше полностью игнорировал `peer` и всегда считал истории звонящего. Теперь берёт нужного владельца; `recent_viewers` и их `users` только для владельца / админов, остальным публичные счётчики (для чужих скрытых историй - нули).
- `stories.sendReaction` - реакция на историю канала: `updateSentStoryReaction` с `peerChannel` и каналом в `chats`; `updateNewStoryReaction` получают админы канала, а не только владелец-пользователь.
- `stories.getStoryReactionsList` - то же для канала.
- `stories.exportStoryLink` - канал: `t.me/<username>/s/<id>`, у приватного `t.me/c/<id>/s/<id>`; несуществующая или невидимая звонящему история - `STORY_ID_INVALID`.
- `stories.togglePeerStoriesHidden` - канал: список скрытых хранится по ключу канала, у остальных устройств приходит `updateChannel`; в `channel` теперь честный `stories_hidden` для каждого зрителя (раньше всегда `False`).
- Альбомы: `stories.getAlbums`, `getAlbumStories`, `createAlbum`, `updateAlbum`, `reorderAlbums`, `deleteAlbum` для канала (изменять - создатель / админ с `post_stories`, `CHAT_ADMIN_REQUIRED` остальным; смотреть - все, кому видна хотя бы одна история альбома; в ответе канал лежит в `chats`).
Тест: `python3 tools/tests/test_channel_stories_smoke.py` (35 проверок на настоящих обработчиках и временной БД).

---

# access_hash как в настоящем Telegram (per-viewer)

Раньше `access_hash` пользователя/канала/фото/документа был один на объект (случайное число в БД, у аватаров вообще `access_hash == id`), поэтому один утёкший хэш подходил любому. Теперь модуль `velkryn/access_hash.py`: `access_hash = HMAC-SHA256(секрет сервера, kind | id объекта | id смотрящего)`, 63 бита, ничего не хранится. Один и тот же объект у разных пользователей имеет разные хэши; хэш нельзя угадать без секрета; хэш, выданный Алисе, Бобу не подходит.

* Секрет: `VELKRYN_AH_SECRET` или `data/secrets/access_hash.key` (создаётся при первом запуске, 0600). Смена секрета = все хэши клиентов устаревают (клиенты получают новые через getDialogs/resolveUsername и т.д.).
* Смотрящий берётся из контекста запроса (`current_user()` выставляет его), либо явно (`to_tl_user(..., viewer_id)`, `to_tl_channel(c, me_id)`); `as_viewer(uid)` - для объектов, строящихся для чужого push. `row_to_tl_message` и `build_message_media_tl` строят медиа под получателя.
* Выдача: `user`, `channel` (+`migrated_to`), `photo` (сообщения, аватары, истории), `document` (включая стикеры/темы), `inputPeer*` в messages_extra/more, chatlists, bot-inline, виртуальные наборы стикеров (`access_hash` больше не равен id).
* Проверка (constant-time): `resolve_input_user/peer/channel`, contacts-резолверы, `upload.getFile` (photo/document), `inputMediaPhoto/Document` в sendMedia, `photos.updateProfilePhoto`, `account.saveMusic` (раньше при несовпадении принимали по id), CHANNEL_PRIVATE-маппинг. Нулевой/чужой ненулевой хэш для постороннего пользователя/канала -> отказ. Исключение (осознанное): пользователь, с которым у смотрящего уже есть связь (контакт/ЛС/общий чат), принимается и с устаревшим хэшем - на случай push-ов, собранных в контексте другого пользователя.
* Не менялось (глобальные, как в настоящем TG): наборы стикеров, обои, темы, игры, bot-apps, групповые звонки, секретные чаты/файлы, web-файлы - они и так случайные на объект и проверяются.
* Тесты: `test_access_hash_unit.py`; остальные тесты через `tools/tests/ah_shim.py` пересчитывают хэши под вызывающего (как реальный клиент). 61/61.

## Layer 227: документы в richMessage и синхронный webView
- `inputRichMessage*.documents` сохраняются (`_doc_ids`) и отдаются в `richMessage.documents` через `media_document_tl`; фото теперь собираются через `media_photo_tl`, а при отсутствии строки в media_files - через `photo_tl_dict`.
- `channels.joinChannel` / `messages.importChatInvite` для 227-клиента при заявке с бот-стражем ждут ответ бота до 3 с (`GUARD_WAIT_SECONDS`). Если бот ответил `webView`, вызов сразу возвращает `messages.chatInviteJoinResultWebView` (bot_id, url, query_id, users=[бот]); `updateJoinChatWebViewDecision` при этом тоже уходит. Иначе - прежнее `INVITE_REQUEST_SENT`.

## server.py: закрыты все 20 TODO
- `CURRENT_SESSION_ID` (ContextVar) выставляется в `_run_handler` - session_id доступен и глубже по стеку.
- Счётчики content-related сообщений и seq_no теперь по session_id (`dict`, не больше 64 сессий на соединение), а не один на соединение.
- Входящий seq_no проверяется: чётность (коды 34/35) - предупреждение в лог; ответ `bad_msg_notification` только при `VELKRYN_ENFORCE_SEQNO=1`. «Слишком низкий/высокий» (32/33) только в debug: официальные клиенты делят одну последовательность между соединениями.
- `register_auth_key(auth_key_id, auth_key, initial_salt, initial_salt_until)` - без `shared`; реестр хранит свой маленький namespace, а не весь scratch-объект рукопожатия.
- Неожиданное незашифрованное сообщение, msg_id не кратный 4 и неизвестный конструктор в незашифрованном пакете закрывают соединение (`Disconnection`) вместо `RuntimeError`. Часы незашифрованных сообщений не проверяются (до рукопожатия они могут врать).
- `handle_encrypted_message` вызывает `propagate(..., just_return=True)` и сам отправляет ответ (в том числе контейнер: `just_return` теперь работает и для `msg_container`).
- `encrypt` разделён: `_frame_single` / `_frame_container` (msg_id и seq_no), `_seal` (шифрование), типизированные `encrypt_single` / `encrypt_container`; `encrypt` оставлен совместимым.
- msg_id ответа всегда из монотонного `msg_id(in_reply=...)`; раньше для не content-related ответов брался `msg_id запроса + 1` (мог идти назад при кривых часах клиента, два таких ответа на один запрос совпадали, а для элемента контейнера без исходного запроса падал на `None`).
- `InvalidConstructor` в `worker` обрабатывается отдельной веткой.

## messages.sendMessage: подтверждение отправки (сообщение висело на часиках)
- В личных чатах `sendMessage` отвечал `updateShortSentMessage` - там только id/pts/date: ни тела сообщения, ни `rich_message`, ни `updateMessageID`. Клиент 227 не мог собрать подтверждённое сообщение, и оно оставалось на часиках до перезахода в чат (история подгружалась заново).
- Теперь ответ клиенту (`layer227.py: expand_sent`, подключён через `Server.result_filters` и применяется в `Client._run_handler` только на границе RPC; внутренние вызовы цепочки `sendMessage` - боты, пересылка, платные сообщения - по-прежнему получают `updateShortSentMessage`) - это - полный `updates`: `updateMessageID(id, random_id)` + `updateNewMessage` с готовым сообщением (в т.ч. `rich_message`), как уже в группах и каналах. Для сообщений в избранное и в личку.
- Тест: `test_layer227_smoke.py` проверяет форму ответа, `random_id` и `rich_message` внутри.

## Сообщение висит на часиках, пока не перезайдёшь в чат (повторная отправка отбрасывалась как дубликат)
- Причина: защита от повторов (`_dedup`) занимает msg_id запроса сразу при получении. Если соединение рвалось до того, как у запроса появился ответ (отменённая задача, сброшенное соединение, ошибка), то повтор того же msg_id на новом соединении отбрасывался как дубликат, а кэшированного ответа не было. Клиент ждал вечно; перезаход в чат создавал новый запрос, который находил уже сохранённое сообщение по `random_id` - и «отправлялось».
- Исправление (`server.py`: `Client._release_unanswered`, `Server.release_msg_id`): если запрос завершился исключением/отменой без ответа, его msg_id освобождается, и повтор выполняется. Если ответ был создан, он кэшируется до записи в сокет, и потерянный ответ просто пересылается из кэша (как и раньше).
- Новый сквозной тест `tools/tests/test_send_roundtrip_smoke.py`: рукопожатие, зашифрованный `sendMessage`, потеря ответа, повтор на новом соединении, прерванный запрос.

## ping_delay_disconnect не content-related
- Клиент шлёт `ping_delay_disconnect` как `ping`: с чётным seq_no и без требования подтверждения. Сервер считал его content-related, из-за чего в логе были предупреждения `invalid seq_no parity (code 35)`, а сообщение отслеживалось как требующее ack. Теперь он в списке не-content-related (`Client.is_content_related`); тест в `test_send_roundtrip_smoke.py`.

## Слои 224-227: слой запоминается на auth-ключ, а не на TCP-соединение
- Причина «сообщения не отправляются на 224-227 (на 223 идеально)»: слой клиента запоминался только на соединении, где пришёл `invokeWithLayer`. Клиент шлёт его один раз на инициализированное соединение, а новые TCP-соединения с тем же auth-ключом (переподключение, медиа-соединения, после рестарта сервера) его не повторяют. Сервер кодировал ответы и пуши в классической схеме 223; клиент 224-227 не мог их разобрать, сбрасывал соединение, а сообщение оставалось на часиках. Для 223 схема совпадает, поэтому там всё работало.
- Теперь `Server.remember_layer` / `layer_for_key` (память + таблица `auth_key_layers`, переживает рестарт сервера); соединение без собственного `invokeWithLayer` берёт слой своего ключа при первом же зашифрованном пакете (`Client.handle_encrypted_message`).
- Тест: `test_send_roundtrip_smoke.py` (новое соединение отвечает конструктором `message` слоя 227 и слой лежит в БД).

## Слой клиента: ещё три способа узнать его без invokeWithLayer
- `layer_for_key` ищет слой по цепочке: сам ключ -> постоянный ключ, к которому привязан временный (PFS) -> временные ключи этого постоянного -> самый свежий слой среди других ключей того же аккаунта.
- Слой выводится из самого запроса: конструкторы, существующие только с слоя N (например, `messages.sendMessage` / `editMessage` / `saveDraft` слоя 227), доказывают, что клиент говорит минимум на N (`Client._layer_hint`; пишется в лог `layer N inferred from the request's constructors`). Для 224-226 такого признака у обычных запросов почти нет - там работают только объявления через invokeWithLayer и цепочка выше.
- `VELKRYN_DEFAULT_LAYER=227` (необязательно): слой для соединения, чей слой выяснить никак не удалось. По умолчанию не задан = классическая схема 223, как раньше.
- Диагностика (DEBUG): каждая отправка пишет `SEND key=... layer=<схема> announced=<слой> [типы] msg_id=...` - по этой строке видно, в какой схеме сервер ответил клиенту.

## Layer 228: заглушек не осталось
- `communities.*` реализованы по-настоящему (`velkryn/methods/messages/communities.py`): сообщество - строка в `chats` с `kind='community'`, админ - создатель, участник - создатель или участник любого привязанного чата. Таблицы `community_meta`, `community_peers` (linked / pending, visible), `community_collapsed`, `community_bans`.
  - `create` - сообщество + первая привязка канала/супергруппы (нужны права админа в чате; чат может быть только в одном сообществе).
  - `togglePeerLink` - `visible` / `hidden` / `deleted`; админ сообщества привязывает свои чаты сразу, админ чужого чата подаёт заявку (pending).
  - `getPeerLinkRequests` (пагинация по `offset`), `togglePeerLinkRequestApproval`, `toggleAllPeerLinkRequestApproval` (одобрить / отклонить, только админ сообщества); заинтересованным уходит `updateChannel`.
  - `toggleParticipantBanned` - бан во всех привязанных чатах (`chat_bans` + удаление из участников), `unban` снимает только баны сообщества.
  - `getParticipantJoinedChats`, `getJoinedCommunities`, `toggleCommunityCollapsedInDialogs` (флаг на пользователя).
  - `channel.linked_community_id` выдаётся в `to_tl_channel`; `access_hash` сообщества - per-viewer, как у каналов.
- `ephemeral.getCallbackAnswer`: получатель нажимает кнопку эфемерного сообщения, бот получает `updateBotCallbackQuery` (`msg_id` = id эфемерного сообщения) и отвечает обычным `messages.setBotCallbackAnswer`; `BOT_RESPONSE_TIMEOUT`, `DATA_INVALID`, `MESSAGE_ID_INVALID` (чужое сообщение / без клавиатуры).
- Исправлено: `ephemeral.sendMessage` падал на `reply_markup` с callback-кнопкой (bytes не сериализовались в JSON) - теперь данные сохраняются и восстанавливаются.
- Тесты: `tools/tests/test_layer228_smoke.py` - 59 проверок (communities, раунд-трип callback); весь набор `tools/run_tests.py` проходит.


## Layer 229

Схема: `tools/resources/layer229.tl` (дельта над 228, 56 новых id), поля без смены id внесены на месте (chatFull/channelFull.has_welcome_messages, chatAdminRights.manage_welcome_messages, replyKeyboardMarkup.force_reply, pageBlockTable.compact, forwardMessages.from_ephemeral, communities.create.hidden). `gen_layers.py` теперь генерирует и 229.

Реализованы полностью (были раньше, изменены):
- `messages.forwardMessages(from_ephemeral)` — пересылка эфемерных сообщений (noforwards -> CHAT_FORWARDS_RESTRICTED).
- `communities.create(hidden)`.
- `ephemeral.sendMessage` (welcome / anchor / invert_media / noforwards / rich_message, peer необязателен), `ephemeral.deleteMessage` (peer необязателен), `ephemeralMessage` 229, `updateEphemeralBotCallbackQuery` для ботов на 229.
- `messages.composeRichMessageWithAI` (text необязателен), `messages.chatInviteJoinResultWebView` (только query_id) + реальный `messages.requestChatJoinWebView`.
- Кнопки: хендлеры и хранилище остаются в классическом виде; для клиентов >=229 `keyboardButton*`/`replyInlineMarkup` конвертируются в `keyboardButton{type}` / `keyboardInlineButton{type}` при encode, и обратно при decode (`layers.normalize_decoded`). Разметка хранится в форме 228 (`STORAGE_LAYER`).

Новые методы (реализованы реально): `ephemeral.editMessage/getWelcomeMessages/deleteWelcomeMessage/deleteAllWelcomeMessages` (шаблоны приветствия хранятся в `ephemeral_messages.welcome`, hash для NotModified), `auth.initFirebasePnvLogin/finishFirebasePnvLogin/firebasePnvSignUp` (токен — JWT HS256, подписанный `VELKRYN_FIREBASE_PNV_SECRET`; без переменной вход отключён, т.к. ключи Google офлайн не проверить). Новые типы зарегистрированы для encode/decode.

Не сделано: media в ephemeral-сообщениях, linked_community_id у user (только проброс поля).
Тесты: `tools/tests/test_layer229_smoke.py`.


## Аудит безопасности слоёв 224–229 (ручной, без idor_stand)

Исправлено:
- **layer227 `messages.editMessage(rich_message)`** — rich-форма записывалась ДО проверки прав: любой мог перезаписать rich-содержимое чужого сообщения (IDOR). Теперь предварительная проверка `_may_edit` (своё сообщение в этом диалоге / админ чата).
- **rich_message (photos/documents/files)** — фото и документы принимались по голому id; теперь проверяется per-viewer `access_hash` (иначе чужое медиа можно вставить в своё сообщение). Добавлены лимиты глубины (40) и числа файлов (100).
- **ephemeral.sendMessage** — бот мог показать сообщение любому пользователю в чужом диалоге/чате. Теперь: личка — только с самим получателем (и не заблокирован), чат — бот и получатель участники. Лимиты: 600/мин на бота, 200 сообщений на (бот, получатель), 10 welcome на бота, TTL 24 ч; welcome всегда публичный (receiver=0). Лимиты на жалобы (с дедупликацией) и callback'и.
- **reply_markup ботов** (ephemeral, гостевой чат и общий `normalize_markup`) — санитизация: ≤100 рядов/кнопок, ≤8 в ряду, callback data ≤64 байт, текст ≤256, URL только http(s)/tg/ton/mailto/tel (отбрасывается `javascript:` и т.п.).
- **messages.setBotGuestChatResult** — нет ответа в чат, где бот забанен или откуда вышел вызвавший пользователь.
- **messages.checkUrlAuthMatchCode** — перебор кода ограничен (5 попыток / 10 мин на домен).
- **aicompose** — хэш `getTones` больше не включает чужие промпты (оракул подбора); лимит сохранённых тонов (100); лимиты на AI-движок (compose/translate/getToneExample).
- **bots.createBot** — лимит 20 ботов на владельца и 10/час; **bots.requestWebViewButton** — ограничение числа активных кнопок; **bots.editAccessSettings** — ≤100 пользователей.
- **messages.reportReadMetrics** — границы чисел (переполнение int64 роняло обработчик), лимит частоты; **messages.reportMusicListen** — документ только с access_hash (нельзя перебирать id).
- **messages.toggleNoForwards (личка)** — запрос на отключение: проверка блокировки и лимит 3/сутки на пару (спам служебными сообщениями).
- **account web-browser exceptions** — ≤200 на пользователя; **communities** без изменений (проверки доступа корректны).
- **auth Firebase PNV** — rate limit на init/finish, ограниченное состояние; **GUARD_URLS** — ограничен.
- `layers.STORAGE_LAYER` — разметка хранится в форме 228.

---
# Слой 232: правки по аудиту безопасности
См. `SECURITY_AUDIT_RU.md` → «Слой 232». Главное: подарок, выведенный в кошелёк, больше нельзя передать/продать/предложить (`gifts.py`, `gift_market.py`, `payments_ext.py`, `layer232.py`); карточка кошелька не раскрывает баланс; защита от совпадения id чата и пользователя; одноразовый `tmp_password`; кулдаун вывода; лимиты и валидация входных данных.


## Игры-стикеры (кубик, дартс, мяч, боулинг, слоты): тихий вылет Android
- Причина: набор кадров считался годным при `>= 2` кадрах. Android индексирует кадры по значению броска, а слот-машина читает кадры до индекса 20 без проверки границ (`SlotsDrawable`: `documents.get(num)`), поэтому неполный набор = IndexOutOfBounds = вылет без лога.
- `sticker_db.dice_min_frames()/dice_ready_set()`: кубик/дартс/боулинг >= 7 кадров, мяч/баскетбол >= 6, слоты >= 21. Игра объявляется в `emojies_send_dice`, принимается в `inputMediaDice`, отдаётся в `getStickerSet(inputStickerSetDice)` и в `messageMediaDice` только если набор полный; иначе `EMOTICON_INVALID` / `STICKERSET_INVALID` (клиент шлёт обычный эмодзи).
- Запуск сервера пишет в лог игры с неполным набором. Проверка: `python3 tools/dice_check.py`.
- Кадры игр теперь валидируются (`sticker_db.dice_frame_problem`): mime строго `application/x-tgsticker`, размер в БД = реальному, gzip -> JSON Lottie (layers/ip/op/fr/w/h). Android не проверяет кадры и при кривом файле падает нативно в rlottie (без Java-лога); негодный кадр = игра отключена. `tools/dice_check.py` показывает OK/BAD по каждому кадру.
- **Настоящая причина вылета (по логу клиента)**: на `messages.sendMedia(inputMediaDice)` сервер отвечал `updateShortSentMessage`; Android вызывает `updateMediaPaths(msgObj, null, ...)`, ветка `isDice()` делает `sentMessage.media` -> `NullPointerException` сразу после отправки и снова при каждом входе, пока сообщение в чате. Теперь для игр отдаётся полный `updates` (`updateMessageID` + `updateNewMessage`), как у официального сервера (`layer227.py`, `_expand_dice`).

## import_downloaded_assets: импортировал не всё, что скачивал tools/download
- `import_pack` применял к официальным наборам лимиты ПОЛЬЗОВАТЕЛЬСКИХ стикеров (tgs <= 64 КБ, webm <= 256 КБ) и отвергал неизвестные форматы: один большой файл (анимации эмодзи, кадры игр, эффекты) -> весь набор пропускался. Теперь `import_pack(strict=False)` (импортёр): без лимитов, неизвестный формат сохраняется как есть.
- Уже импортированный набор пропускался навсегда. Теперь, если в нём меньше стикеров, чем скачано (или у dice-набора битые кадры), он пересоздаётся (наборы пользователей не трогаются).
- Отсутствующий файл молча сдвигал индексы кадров. Теперь предупреждение со списком номеров; неполный dice-набор не импортируется вообще.
- Все эмодзи стикера берутся из `packs` set.json (раньше только первый `alt`) - у animated_emoji несколько эмодзи на стикер; `text_color` набора сохраняется.
- `tools/download/stickerset.py`: set.json пишется только если скачаны ВСЕ файлы (раньше при сбое набор навсегда считался «up-to-date»); «up-to-date» требует наличия всех файлов на диске; 3 попытки на файл; устаревшие файлы удаляются.
- Подарки: апгрейд-атрибуты пересоздаются и при несовпадении числа узоров (раньше сравнивались только модели).
- Исправление к импорту наборов: когда у стикера несколько эмодзи (animated_emoji), `alt` в `documentAttributeSticker` брался из всей строки; теперь это ПЕРВЫЙ эмодзи (`_apply_document_attributes`, `_doc_emoji`). Наборы, импортированные предыдущей версией, нужно пересоздать: `python tools/cleanup_downloaded_assets.py --only stickersets && python tools/import_downloaded_assets.py --only stickersets`.

---

# Удалённые диалоги возвращались после перезахода

`updates.getDifference` (повтор из журнала pts) заново отдавал `updateNewMessage` для диалогов, которые пользователь удалил / покинул / очистил (`deleteHistory`, `deleteChat*`, `leaveChannel`) - клиент пересоздавал диалог. Теперь `db.message_hidden_for_user` отфильтровывает такие сообщения (не участник чата или id <= `dialog_state.cleared_up_to`).

# «Удалить группу для всех участников»

`messages.deleteChat` от создателя базовой группы (и `messages.deleteHistory` с `revoke` от создателя) раньше только убирали самого создателя. Теперь группа удаляется целиком (`_delete_group_for_all`), всем участникам уходит `updateChat` + `chatForbidden`.

# Дореализация (bots)

- `updateBotCommands` теперь рассылается и для областей `botCommandScopeChats` / `botCommandScopeChatAdmins` (раньше клиенты видели изменения только при следующем `getFull*`): получатели - участники групп, где состоит бот (для `chat_admins` - только админы группы), в пределах `MAX_PUSH_FANOUT`.
- `user.bot_active_users`: у бота отдаётся число уникальных пользователей, переписывавшихся с ним.
- Premium: `help.getPremiumPromo` - `bot_url` с полной схемой (`https://t.me/PremiumBot`), `store_product` у тарифов; `premium_bot_username` = `PremiumBot` (исправление вылета на Subscribe).
- Проверено на заглушках: `test_bots_smoke`, `test_system_bots_smoke`. С реальным клиентом не проверялось.

# Дореализация (TURN, AI)

- **TURN: EVEN-PORT и RESERVATION-TOKEN** (RFC 5766 6.2, `methods/phone/turn.py`): чётный relay-порт; с флагом R соседний порт резервируется на 30 с и выдаётся токен; Allocate с токеном получает именно этот порт (токен одноразовый, принадлежит пользователю; чужой/использованный - 508; EVEN-PORT вместе с токеном - 400). Раньше такие запросы получали 420.
- **TURN: IPv6-релей** (RFC 6156): включается `VELKRYN_CALLS_TURN_PUBLIC_IP6` (публичный IPv6 сервера), relay-сокеты слушают `VELKRYN_CALLS_TURN_BIND6` (по умолчанию `::`). Без настройки запрос IPv6 получает 440, как раньше. Пир другого семейства адресов - 443.
- **AI-композер по HTTP** (`methods/messages/textai.py`): `VELKRYN_AI_URL` (OpenAI-совместимый chat completions: облачный API, Ollama, llama.cpp, vLLM), `VELKRYN_AI_MODEL`, `VELKRYN_AI_KEY`, `VELKRYN_AI_TIMEOUT`. Правка, эмодзи, перевод и любые тоны идут через модель; при ошибке отвечает встроенный движок. `VELKRYN_COMPOSE_CMD` и `COMPOSER` имеют приоритет.
- Тесты: `test_turn_extras_unit.py` (10; IPv6-ветка пропускается, если в среде нет `::1`), `test_textai_http_unit.py` (5, мок-сервер).
- Не сделано: TCP-аллокации TURN (RFC 6062), `botInfo.description_photo/description_document` (нет API установки: BotFather принимает только текст).


## Аудит безопасности #8
См. "Восьмой проход" в SECURITY_AUDIT_RU.md: resolveUsername без входа, fail-closed приватность, срок временного ключа, лимиты контейнеров, tools/unauth_stand.py, test_audit8_smoke.py.

---

# Fix: коллекционные юзернеймы и коды +888

- Купленный юзернейм теперь пишется в `collectibles` (`fragment.getCollectibleInfo`) -> клиент показывает его коллекционным; так же для купленных +888 номеров.
- Новая таблица `user_usernames` (`db.py`: `user_usernames / add_collectible_username / toggle_user_username / reorder_user_usernames`): у аккаунта несколько юзернеймов,
  коллекционный ставится ВТОРЫМ (обычный остаётся), `user.usernames` отдаёт `editable=False` для коллекционных, работают `account.toggleUsername` / `reorderUsernames`, резолв по любому активному.
- Коды для проданных +888: теперь приходят в чат «Telegram» владельца номера (и аккаунта с этим номером) + остаются на сайте; тип кода - обычный «в приложении».

# Fix: +888 номера - только Assign (без входа по ним)

- Купленный +888 номер можно «Assign»-нуть к аккаунту (страница номера): он отображается в профиле (`user.phone`) и находится поиском по номеру (`contacts.resolvePhone` / импорт контактов).
  Родной номер не меняется: вход в приложение и на fragment - только по нему. Снять: «Remove from account». Один показываемый номер на аккаунт.
- Вход по +888 номерам с маркетплейса отключён (`PHONE_NUMBER_INVALID`), коды на сайт и в чат больше не кладутся (`/api/number/code` убран).
- Колонка `fr_numbers.assigned_user_id` добавляется автоматически.

# Market: пользователи продают свои юзернеймы и +888 номера (фикс-цена или аукцион)

- Страница своего юзернейма / номера: форма «Sell» (Fixed price или Auction: стартовая ставка + 1-7 дней). Отмена листинга - «Cancel listing» (аукцион со ставками отменить нельзя).
- Лоты видны во вкладках Usernames / Numbers (фильтр On sale: официальные + перепродажа, с пометкой «Auction · Xh left» / «For sale by owner»).
- Фикс-цена: покупка сразу. Аукцион: минимальный шаг +5 %, Stars ставки замораживаются (списываются), перебитому возвращаются; анти-снайпинг: ставка в последние 5 минут продлевает аукцион на 5 минут.
  Завершение - фоновая задача раз в минуту + при открытии страницы лота / `/market`.
- Продажа: предмет переходит покупателю (снимается с аккаунта/чата продавца, номер отвязывается), продавец получает цену минус комиссия `VELKRYN_FRAGMENT_FEE_PERCENT` (по умолчанию 5, 0 = без комиссии).
- Таблица `fr_listings` создаётся автоматически. Также исправлено: в `fragment.py` был задвоен блок пагинации после предыдущей правки.

## Подарки каналам (stargifts_available)
- Сообщение «This channel can't receive any star gifts» показывает клиент, когда в `channelFull` нет флага
  `stargifts_available`. В настройках канала этого переключателя нет (в TL-схеме нет метода для него) —
  это была недоработка сервера: флаг был захардкожен `False`.
- Теперь `channels.channel_full_extras` отдаёт `stargifts_available=True` для broadcast-каналов
  (не для companion-чата личных сообщений) и `stargifts_count` (число показанных подарков канала).
- Отключить подарки у конкретного канала: `UPDATE chats SET stargifts_disabled=1 WHERE id=...`
  (если колонки нет — добавьте; без неё канал просто принимает подарки).
- `inputInvoiceStarGift` для канала проверяет `channel_accepts_gifts`.

## Передача / перепродажа уникальных подарков каналам (v3)
Причина `PEER_ID_INVALID` из лога: `inputInvoiceStarGiftTransfer` (и `Resale`, и `payments.transferStarGift`) принимали
получателем только пользователя, а канал отклоняли.
- `gifts.py`: `dest_id()` (user / -channel_id), `channel_recipient()`, `administered_channels()`;
  `_unique_for_move`, `buy_resale`, `invoice_spec` (Transfer/Resale) и `payments.transferStarGift` принимают broadcast-канал.
- Владелец-канал: `owned_ids` / `resolve` (inputSavedStarGiftChat с каналом) учитывают каналы, где пользователь создатель/админ;
  `payments_ext.pay_account` / `owned_accounts` — то же, поэтому сохранять/скрывать/конвертировать подарки канала может его админ.
- `_peer()` отдаёт `peerChannel` для отрицательных id (владелец/отправитель-канал); списки users не содержат отрицательных id,
  отправители-каналы попадают в `chats`.
- Передача/перепродажа с участием канала не создаёт сервисное сообщение в личном чате (как и обычный подарок каналу).


# v11: приватность, пересылка историй, чат-папки

**Приватность** (`db.privacy_canon / privacy_decide / check_privacy`, колонка `privacy_rules.rules`)
- Правила хранятся полностью: AllowCloseFriends, AllowPremium, AllowBots / DisallowBots, DisallowContacts, AllowChatParticipants / DisallowChatParticipants, списки пользователей. Раньше close friends сливались с контактами, остальное терялось.
- Порядок проверки: заблокированный -> disallow-users -> allow-users -> chat-списки -> боты -> база (close friends, контакты, premium, все). Неизвестный зритель = посторонний.
- `account.getPrivacy/setPrivacy` отдают и принимают всё это, вместе с `chats` и `users`. Неустановленный PhoneNumber показывается как «мои контакты».
- Теперь применяются: **ChatInvite** (`createChat` / `inviteToChannel` -> `missing_invitees`, `addChatUser` -> `USER_PRIVACY_RESTRICTED`), **VoiceMessages** (`VOICE_MESSAGES_FORBIDDEN` для голосовых и кружков), **AddedByPhone** (`resolvePhone`, `importContacts`), **NoPaidMessages** (бесплатные сообщения для списка).
- **Forwards** решается при показе для каждого зрителя (раньше при пересылке), смена правила действует и на старые пересылки. Скрытый статус -> `userStatusRecently`.

**Пересылка историй** (`methods/stories/story_share.py`)
- Репост: `stories.sendStory(fwd_from_id, fwd_from_story, fwd_modified)` -> `storyFwdHeader`, ссылка всегда на оригинал, фото переиспользуется. Автор виден по его правилу Forwards, иначе только `from_name`.
- В чат: `messages.sendMedia(inputMediaStory)` -> `messageMediaStory` (сама история прикладывается тем, кто ещё может её видеть).
- Можно пересылать свои, канальные и публичные истории; чужие `noforwards` и «для контактов» -> `CHAT_FORWARDS_RESTRICTED`, просроченные -> `STORY_ID_INVALID`.
- `forwards_count` (репосты + пересылки в чаты) и `stats.getStoryPublicForwards` (публичные репосты, копии в публичных чатах).

**Чат-папки**
- `updateDialogFilter`: пиры проверяются и пересоздаются сервером, дубли убираются, пустая папка -> `FILTER_INCLUDE_EMPTY`, у chatlist-папки нет exclude.
- Чаты, из которых пользователь вышел, и удалённые аккаунты убираются из папок при `getDialogFilters`.

Тест: `tools/tests/test_privacy_story_fwd_folders_smoke.py` (54 проверки). Известный старый сбой `test_messages_ext_smoke` (receivedMessages) не связан с этими правками.

## Wear подарка в канале и пересылка историй
- `channels.updateEmojiStatus` принимает `inputEmojiStatusCollectible` (подарок, которым владеет канал, owner = -channel_id); хранится в `chats.emoji_status_collectible`, отдаётся как `emojiStatusCollectible`; пропадает, если подарок ушёл.
- `messages.sendMedia(inputMediaStory)`: ответ теперь полный `updates` (updateMessageID + updateNewMessage с историей) + user/channel автора истории, вместо `updateShortSentMessage` (из-за него пузырь висел на красном «!»). Причина отказа логируется.


## Закрытые пробелы (push, проверка устройства, вывод, importers)

- **Push**: `utils/push_notify.py`, вызывается из `Server.push_to_users` для получателей без живого соединения. APNs (curl --http2): `VELKRYN_APNS_KEY_FILE/KEY_ID/TEAM_ID/TOPIC`; FCM v1: `VELKRYN_FCM_SERVICE_ACCOUNT`; любой другой токен или внешний шлюз: `VELKRYN_PUSH_WEBHOOK`. Если у устройства есть `secret`, уходит зашифрованный payload `p`. Мёртвые токены удаляются, mute учитывается.
- **Проверка устройства**: `utils/attestation.py`. Play Integrity: `VELKRYN_PLAY_PACKAGES` + `VELKRYN_PLAY_SERVICE_ACCOUNT`; APNs secret: `VELKRYN_APNS_SECRET_KEY` (секрет = HMAC-SHA256(ключ, nonce) в hex); reCAPTCHA: `VELKRYN_RECAPTCHA_SECRET` (`..._MIN_SCORE`). Без настроек токен пропускается, как раньше.
- **Вывод Stars**: `getStarsRevenueWithdrawalUrl` требует 2FA, списывает Stars и отдаёт ссылку на `VELKRYN_PAYOUT_URL` (подпись `VELKRYN_PAYOUT_SECRET`, минимум `VELKRYN_PAYOUT_MIN_STARS`, 1000 по умолчанию). Операторские `payout_done/payout_failed` (возврат). `getStarsRevenueAdsAccountUrl` отдаёт `VELKRYN_ADS_ACCOUNT_URL`. Без настроек остаются `*_UNAVAILABLE`. `withdrawStarGift` уже был реализован (кастодиальный кошелёк).
- **getChatInviteImporters**: таблица `chat_invite_importers`, запись при входе по ссылке и при одобрении заявки, фильтр по `link`, `q`, пагинация.

## Коды входа: строгий режим сообщений, входная почта
* По умолчанию код входа — `11111` (`VELKRYN_LOGIN_CODE` меняет его), приходит сообщением от «Telegram» (777000). Старый режим `VELKRYN_RANDOM_CODES` (случайный код в консоль) удалён.
* `VELKRYN_STRICT_MESSAGING=1` — строгий режим: коды случайные, не пишутся в лог и уходят только через провайдеров (`velkryn/utils/messaging.py`):
  Twilio (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM` или `TWILIO_MESSAGING_SERVICE_SID`, `TWILIO_VOICE_FROM`) — SMS и голосовой звонок;
  SMTP (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_SSL`, `SMTP_STARTTLS`) — почта входа, коды подтверждения почты, письмо восстановления 2FA.
* Почта входа: `account.sendVerifyEmailCode` / `account.verifyEmail` (`LoginSetup`, `LoginChange`); адрес виден в `account.getPassword.login_email_pattern`.
  В строгом режиме код входа идёт сначала на почту (`auth.sentCodeTypeEmailCode`), затем SMS и звонок; вход принимает `email_verification`.
  `auth.resetLoginEmail` в строгом режиме ждёт `VELKRYN_LOGIN_EMAIL_RESET_DAYS` (7) дней и пишет владельцу почты.
  Новый аккаунт при режиме «только SMTP» задаёт почту прямо во время входа (`auth.sentCodeTypeSetUpEmailRequired`); существующему аккаунту без почты и без SMS код не отправляется (защита от захвата).
