# Статус Walt API — 17 ноября 2026

## Подтверждено

Пользователь предоставил официальный экран Walt «Подключите своего ИИ-агента»,
который публикует `https://walletbot.me/bot-relay/public-api/mcp`.
Ранее отмеченный блокер независимого подключения снят для этого MCP-интерфейса.
Утверждение paper-only в проверках 11–16 ноября относилось к версии 0.1.

Проверены по сети без торговых действий:

- MCP возвращает OAuth challenge со ссылкой на
  `https://walletbot.me/bot-relay/public-api/oauth/v1/protected-resource`.
- Метаданные объявляют ресурс MCP, сервер авторизации
  `https://walletbot.me/bot-relay/public-api` и scopes `perps.readonly`, `perps.trade`.
- RFC 8414 metadata доступны по
  `https://walletbot.me/.well-known/oauth-authorization-server/bot-relay/public-api`.
  Authorization/token/registration URL берутся из ответа сервера. Используются
  authorization code + PKCE S256, state, localhost callback и refresh token.
- Через официальный Python SDK MCP 2.3 получены схемы методов и руководство,
  баланс отдельного аккаунта агента, пустой список позиций и 130 контрактов.
- Повторный запуск восстановил тот же OAuth client и обновил истёкший access token
  через опубликованный token endpoint; новый торговый аккаунт не создавался.

Walt MCP поддерживает prepare → execute: одноразовый `confirmationToken` имеет
короткий срок действия около 90 секунд. Он не является сообщением ChatGPT.
В автоматическом режиме приложение само проверяет политику риска и передаёт
токен серверу; OAuth-авторизация остаётся обязательной.
SDK может запросить оба объявленных scope даже в локальном режиме чтения;
локальный режим чтения всё равно запрещает все методы записи.

## Проверенные единицы и методы

`balance_get`, `perps_list_positions`, `perps_list_orders`, `perps_get_order`,
`perps_list_contracts`, `perps_latest_rate` используются для проверки состояния.
`perps_readiness` может запросить подготовку отсутствующего аккаунта и поэтому
вызывается только по явному запуску/подготовке счёта.

`perps_prepare_order_place`, `perps_prepare_position_close`,
`perps_prepare_auto_close_set`, `perps_execute_operation` реализованы по схеме сервера.
`amount` — quote margin, а не количество монет. `contract_id=0` — допустимый ETH.
`min_size_quote` — минимальная маржа. Котировка latest_rate — референс последней
минутной свечи, не bid/ask; спред и время исполнения из неё не выдумываются.
Валюта доступного баланса показывается из ответа Walt без самодельной конвертации.

## Ограничения проверки

Во время разработки не вызывались реальные prepare/execute и не открывались сделки.
Форма результата исполнения, частичные исполнения и серверные SL/TP проверены
локальными имитациями, но ещё не фактической сделкой на этом счёте.
При неизвестном результате, отсутствии order ID или таймауте исполнение
записывается как uncertain, повтор запрещён. Нет предположения об idempotency keys.
Проверенного sandbox/testnet Walt не найдено. Суточный прогон live не выполнялся.
Полноценный live-запуск требует владельческого действия «Запустить автобота».

## Официальные материалы

- [MCP transport и OAuth](https://modelcontextprotocol.io/specification/latest/basic/authorization).
- [Python SDK MCP](https://github.com/modelcontextprotocol/python-sdk).
- [Walt agentic account](https://help.walt.io/article/1153-agentic-account).
- [Условия perpetuals Walt](https://walt.io/docs/perps_terms).
- [Публичный источник Hyperliquid](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api).

Встроенный публичный каталог/свечи и подключение исполнения — разные источники.
При расхождении цен, устаревании сигнала, недостатке истории или нарушении риска вход запрещён.
