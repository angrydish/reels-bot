# CI и деплой на VPS с 512 МБ RAM

После слияния PR в `main` GitHub Actions выпускает образ в GHCR и GitHub Release. Установка на VPS выполняется вручную: `cd /opt/reels-bot`, затем команда `./update.sh` с версией и digest из релиза. Состояние: `./update.sh status`. Откат: `./update.sh rollback`.

## Установка из клона

Для новой установки выполни [быстрый запуск](../README.md#быстрый-запуск). С версии 2.6.0 копировать служебные файлы в корень клона не нужно. Если бот уже работает, обновляй его в прежнем каталоге: новый клон с одним `.env` не содержит базы, cookies, сертификатов и истории отката.

С 2.7.0 один Compose (2.24.4+) поддерживает два варианта. При обновлении сначала выполни `git pull --ff-only`.

| Сервис | Пакет GHCR | Теги |
|---|---|---|
| `bot` | `ghcr.io/angrydish/reels-bot` | `latest`, `v2.7.0` |
| `web` | `ghcr.io/angrydish/reels-bot-web` | `latest`, `v2.7.0` |
| `caddy` | `ghcr.io/angrydish/reels-bot-caddy` | `latest`, `v2.7.0` |

- **Сборка:** `docker compose up -d --build --pull never`. Доступ к приватным пакетам не нужен. Docker может скачать базовые образы для сборки.
- **Готовые образы:** Linux amd64, `docker login ghcr.io` с `read:packages` и доступом к нужным пакетам. Выполни `docker compose pull && docker compose up -d --no-build --pull never`. Для отдельного сервиса, например Web: `docker compose pull web && docker compose up -d --no-deps --no-build --pull never web` при работающем боте.

Сборка и загрузка заменяют одни и те же локальные теги `latest`. Обычный `up` может запросить `latest` в реестре. Для применения настроек с текущими локальными образами используй `docker compose up -d --no-build --pull never`. Для отключения Mini App сначала выполни `docker compose down` со старым `.env`, затем выставь `VIDIK_ENABLED=false` и запусти снова. После замены токена бота пересоздай все сервисы с `--force-recreate`.

**Установка заданной версии с резервным копированием:** Linux amd64, Python 3, Docker с Buildx и Compose, минимум 2 ГиБ свободного места, доступ к GHCR. Запусти `./update.sh 2.7.0` после публикации релиза. Скрипт скачает образы, сохранит копию `data/` и проверит запуск. Для следующих версий обновляй checkout до нужного тега и запускай `./update.sh X.Y.Z`. Обновлятор выбирает версии по digest отдельно от Compose с `latest`. Для выпусков до 2.7.0 он использует прежние теги `vX.Y.Z-web` и `vX.Y.Z-caddy`.

Не запускай оба способа параллельно с одним токеном. Для VPS с 512 МиБ памяти используй готовые образы: сборка Web и Caddy требует дополнительной памяти.

## Резервный выпуск без GitHub Actions

### На компьютере (Linux/WSL, Git, Python 3, Docker с Buildx и Compose, GitHub CLI)

Один раз: `docker login ghcr.io -u angrydish` с classic PAT `write:packages` через запрос пароля. Для GitHub Release используется отдельная авторизация `gh auth login` с доступом к приватному репозиторию. Если `gh` уже авторизован, но не видит пакет, выполни `gh auth refresh -h github.com -s read:packages`: это позволяет проверить, что пакет приватный. Секреты в репозитории и аргументах команд не нужны.

1. В ветке обнови `VERSION` и `CHANGELOG.md`, сделай коммит с Conventional Commit заголовком. `./release.sh --check` на чистой ветке собирает Linux/amd64 из `git archive`, проверяет метаданные, запускает тесты с лимитами и пробный запуск/откат в отдельном проекте без сети. Обращения к Docker Hub и источникам зависимостей при сборке возможны.
2. После squash merge PR в `main` выполни на ПК:

```bash
git switch main
git pull --ff-only origin main
./release.sh
```

Скрипт проверяет актуальность `main`, связь с PR, приватность пакета и включённые immutable releases. Публикует проверенный образ `ghcr.io/angrydish/reels-bot:vX.Y.Z` и GitHub Release. Выводит команду VPS с точным digest. При повторном запуске существующий образ скачивается и заново проверяется, чужой commit под тем же тегом отклоняется. Запускай публикацию с одного ПК; не включай параллельно release workflow. Публикация не перезапускает VPS.

### На уже настроенной VPS

Один раз под владельцем `/opt/reels-bot` войди в GHCR: `docker login ghcr.io -u angrydish`. Введи [отдельный classic PAT только с read:packages](https://github.com/settings/tokens/new?scopes=read:packages&description=reels-bot-vps) как пароль. При истечении токена повтори вход. Команды используют Docker CLI, Buildx, Compose и Python 3.

Установи утилиту и единый Compose из проверенного checkout (пример для `v2.5.0` после публикации, можно также взять файлы из `reels-bot-v2.5.0-deploy.tar.gz` внутри GitHub Release):

```bash
cd /opt/reels-bot-src
git fetch origin tag v2.5.0
git switch --detach v2.5.0
install -d -m 700 /opt/reels-bot/deploy
install -m 600 deploy/deploy.py deploy/update.py /opt/reels-bot/deploy/
install -m 644 deploy/compose.prod.yaml /opt/reels-bot/compose.prod.yaml
install -m 700 update.sh /opt/reels-bot/
cd /opt/reels-bot
./update.sh status
```

Проект на VPS уже содержит `.env`, `data/`, `tmp/`, `secrets/`. Не распаковывай архив поверх рабочего каталога. Если редактировал Compose вручную, сохрани локальные настройки. Для дальнейших запусков исходники на VPS не нужны.

- Установка: выполни команду с digest из GitHub Release. Короткая форма `./update.sh 1.2.1` сама разрешает тег в digest через GHCR, но не сверяет его с GitHub Release. Обе формы скачивают по digest до остановки бота, проверяют версию, архитектуру, источник и healthcheck. Требуется 2 ГиБ свободного места перед pull.
- `./update.sh status` показывает фактический образ, версию, здоровье, перезапуски и доступный откат. Если `1.2.0` ставилась вручную и старый `.deployment/current.json` не соответствует контейнеру, до первого успешного обновления будет `no matching local record`.
- `./update.sh rollback` использует локальный ID предыдущего образа без GHCR. При обновлении и откате создаётся резервная копия `data/` после остановки бота. База не восстанавливается поверх новых данных. После успешного запуска проверь `/status` в Telegram. Старые ручные теги и образы других проектов автоматическая очистка не удаляет.

### Обновление вместе с Mini App

В `.env` бота задай `VIDIK_ENABLED=true`, `VIDIK_CHAT_IDS` (отрицательные ID групп через запятую) и `DUCKDNS_NAME` (метка без `.duckdns.org`). Нужен стандартный `data/bot.sqlite3`. Если на том же сервере работает штатное демо `/opt/vidik-preview`, утилита скопирует секрет DuckDNS и повторно подключит тома сертификатов. Для чистой установки положи токен DuckDNS в `secrets/duckdns` с правами `600`. Токен бота берётся из `BOT_TOKEN`. Дополнительные параметры описаны в [инструкции](MINIAPP.md).

```bash
cd /opt/reels-bot
./update.sh 2.5.0
./update.sh status
```

Скрипт скачивает образы по digest, останавливает Web и бота, копирует `data/`, запускает бота, затем Web и Caddy. Проверяет готовность, режим `live` и фактические ID. `./update.sh rollback` возвращает предыдущие образы без обращения к GHCR. `.env` и база не откатываются. Для отключения интерфейса поставь `VIDIK_ENABLED=false` и повтори команду с текущей версией. Не удаляй тома прежнего демо: они продолжают использоваться.

## Дополнительная автоматизация: SSH-деплой через Actions (выключен)

**Ветка → PR с CI → squash merge в main → версия / тег / GitHub Release / private GHCR → SSH → VPS → проверка запуска.**

- CI проверяет pull request в `main` и поддерживает ручной запуск на рабочей ветке. После merge в `main` отдельный `Release and deploy` проверяет происхождение commit из PR, версию/changelog, собирает и тестирует все образы, публикует релиз и при включённом автодеплое запускает deployment. На PR нет публикации и серверных secrets. Прямой push в `main` запрещён защитой ветки и дополнительно не принимается release workflow.
- Сборка выполняется **на GitHub**, не на VPS. Тесты идут при 1 CPU / 384 МиБ, без сети, с read-only rootfs; есть настоящие FFmpeg-проверки и отдельный Docker smoke-тест деплоя/отката в одноразовом проекте.
- Публикуется тот же образ, который проверен перед push. На VPS передаётся неизменяемый `ghcr.io/angrydish/reels-bot@sha256:…`, не `latest`. Приватность пакета проверяется до и после публикации.
- Каждая версия имеет Git-тег `vX.Y.Z`, соответствующий GHCR tag и OCI labels с точным commit и URL GitHub Release. В релизе есть changelog, `release.json`, установочный комплект без секретов и SHA256-суммы. Повторный выпуск не перезаписывает существующий образ, тег или файлы. Порядок разработки и восстановления: [CONTRIBUTING.md](CONTRIBUTING.md).
- Образ скачивается до остановки старого бота. После остановки копируется `data/` вместе с SQLite WAL/SHM, запускается новый контейнер.
- После успешного healthcheck и записи релиза выполняется адресная очистка старых production-образов бота: остаются текущий и предыдущий для rollback. Ошибка очистки не откатывает здоровый контейнер.
- Успех требует успешных Telegram `getUpdates`, живого обработчика, отсутствия рестартов и стабильного healthcheck в течение 20 секунд. Конкретный Instagram/YouTube-ролик эта проверка не проверяет.
- Если запуск не удался, возвращается предыдущий **локальный image ID**, без сборки и скачивания. **База автоматически не откатывается**, чтобы не потерять новые данные; снимок остаётся для осознанного ручного восстановления.
- GitHub concurrency и серверный `flock` исключают параллельные деплои. Устаревший commit не разворачивается поверх нового `main`.
- BOT_TOKEN, cookies и база остаются на VPS. Сервер получает временный `GITHUB_TOKEN` только с `packages: read` через stdin. Временный Docker config удаляется после операции; постоянный PAT на сервере не нужен.

**Для нового сервера автодеплой выключен до настройки secrets и переменной `AUTO_DEPLOY`.** В текущей конфигурации `Release and deploy` публикует релизы, но пропускает шаг `Deploy production` при push (`AUTO_DEPLOY=false`). Не присылай приватный SSH-ключ, токен бота или cookies в чат.

## Требования

- Linux **x86_64 / amd64** (`uname -m`). Для ARM сначала нужно изменить и проверить сборку: текущий workflow собирает amd64.
- Docker Engine, Docker Compose V2 (рекомендуется 2.20+), Python 3.10+, sudo, OpenSSH.
- Минимум **2 ГиБ свободного диска перед обновлением**, место для двух образов и резервных копий. Образ с FFmpeg/Node.js занимает заметное место на диске, но все библиотеки постоянно в RAM не загружаются.
- Исходящий HTTPS к GHCR/GitHub, Telegram, Instagram, YouTube, TikTok и их CDN; входящий доступ GitHub-hosted runner к SSH-порту. Домен, HTTP-порт и webhook не нужны.
- Не устанавливай self-hosted Actions runner на эту VPS. Swap может помочь Docker при распаковке, но скрипт настройки ОС/firewall/swap не меняет.

## 1. Подготовить сервер один раз

На VPS из прежнего каталога проекта:

```bash
cd ~/reels-bot
git pull --ff-only
docker compose stop bot
```

Останови также экземпляры через другой Compose-проект/systemd, если они есть. Два бота на одном токене запускать нельзя. Старые `.env`, `data/`, `secrets/` не удалять.

Команды ниже — для **первого переноса**, не для перезаписи уже работающего `/opt/reels-bot`:

```bash
sudo install -d -m 700 /opt/reels-bot
sudo install -d -m 700 /opt/reels-bot/data /opt/reels-bot/secrets /opt/reels-bot/tmp
sudo install -m 600 .env /opt/reels-bot/.env
sudo cp -a data/. /opt/reels-bot/data/
# Если cookies есть:
sudo cp -a secrets/. /opt/reels-bot/secrets/
sudo chown -R root:root /opt/reels-bot
sudo install -m 644 deploy/compose.prod.yaml /opt/reels-bot/compose.prod.yaml
sudo install -m 755 deploy/deploy.py /usr/local/sbin/reels-bot-deploy
```

Если `data/` или `secrets/` ещё нет, соответствующий `cp` пропусти. Старый каталог оставь резервной копией. Если настройка не закончена, старого бота можно запустить прежней командой, не запуская новый одновременно.

Проверь локально на сервере, не публикуя `.env`:

- `DATABASE_PATH=data/bot.sqlite3` либо путь внутри `/app/data/`.
- Cookies: `INSTAGRAM_COOKIES_FILE=/app/secrets/instagram.txt`, файл в `/opt/reels-bot/secrets/instagram.txt`.
- `ALLOWED_CHAT_IDS` ограничивает доступ твоими чатами.

Production rootfs read-only, capabilities сброшены, `no-new-privileges` включён. `data/` и дисковая `tmp/` доступны для записи, cookies — только для чтения. Для `/tmp` **не используется tmpfs**: ролики не занимают RAM как файловое хранилище.

## 2. Ограниченный SSH-ключ для CI

На своём компьютере в локальном клоне:

```bash
mkdir -p secrets
ssh-keygen -t ed25519 -N '' -f secrets/vps_deploy -C reels-bot-github-actions
```

`secrets/` исключён из Git и Docker. Не используй для CI свой личный root-ключ.

На VPS:

```bash
sudo useradd --create-home --shell /bin/sh reels-deploy
sudo install -d -o reels-deploy -g reels-deploy -m 700 /home/reels-deploy/.ssh
sudo visudo -f /etc/sudoers.d/reels-bot-deploy
```

В sudoers добавь:

```sudoers
reels-deploy ALL=(root) NOPASSWD: /usr/local/sbin/reels-bot-deploy
```

```bash
sudo chmod 440 /etc/sudoers.d/reels-bot-deploy
sudo visudo -cf /etc/sudoers.d/reels-bot-deploy
sudoedit /home/reels-deploy/.ssh/authorized_keys
```

В `authorized_keys` одна строка: вместо `AAAA…` публичный ключ из `secrets/vps_deploy.pub`:

```text
restrict,command="sudo -n /usr/local/sbin/reels-bot-deploy" ssh-ed25519 AAAA… reels-bot-github-actions
```

```bash
sudo chown reels-deploy:reels-deploy /home/reels-deploy/.ssh/authorized_keys
sudo chmod 600 /home/reels-deploy/.ssh/authorized_keys
```

**Не добавляй пользователя в группу `docker`**: это практически root. Ключ не получает обычный shell, SFTP, forwarding или agent. Entry point принимает только ограниченный JSON с digest образа этого проекта и временной авторизацией GHCR; удалённые пути/команды не исполняются. Скрипт и Compose на сервере root-owned и обновляются администратором отдельно.

## 3. Проверить SSH host key

Через доверенную консоль провайдера или проверенный SSH-сеанс:

```bash
sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Локально, подставив реальный адрес и порт:

```bash
ssh-keyscan -p 22 -t ed25519 VPS_ADDRESS > secrets/vps_known_hosts
ssh-keygen -lf secrets/vps_known_hosts
```

**Сравни SHA256 fingerprint с сервером по доверенному каналу.** Сам по себе `ssh-keyscan` сервер не удостоверяет. Только после совпадения сохраняй файл в GitHub. В workflow нет слепого сканирования и `StrictHostKeyChecking=no`/`accept-new`.

## 4. Настроить GitHub secrets и variables

`angrydish/reels-bot → Settings → Secrets and variables → Actions`, repository secrets:

| Secret | Значение |
| --- | --- |
| `VPS_HOST` | IP/DNS без `ssh://`, пользователя и порта |
| `VPS_USER` | `reels-deploy` |
| `VPS_SSH_KEY` | Полное содержимое приватного `secrets/vps_deploy` |
| `VPS_KNOWN_HOSTS` | Содержимое проверенного `secrets/vps_known_hosts` |

Variables: `VPS_PORT=22` (или свой порт), `AUTO_DEPLOY=false` либо пока отсутствует.

Локально через GitHub CLI:

```bash
gh secret set VPS_HOST --repo angrydish/reels-bot
gh secret set VPS_USER --repo angrydish/reels-bot --body reels-deploy
gh secret set VPS_SSH_KEY --repo angrydish/reels-bot < secrets/vps_deploy
gh secret set VPS_KNOWN_HOSTS --repo angrydish/reels-bot < secrets/vps_known_hosts
gh variable set VPS_PORT --repo angrydish/reels-bot --body 22
gh variable set AUTO_DEPLOY --repo angrydish/reels-bot --body false
```

BOT_TOKEN, cookies и `.env` в GitHub не нужны. GHCR использует автоматический `GITHUB_TOKEN`. Если пакет с этим именем уже существовал, он должен быть приватным и давать Actions-доступ этому репозиторию; при невозможности проверить приватность workflow остановится.

GitHub Environment с required reviewers не обязателен: его доступность для приватных репозиториев зависит от тарифа. Workflow регистрирует deployment `production` через API, не требует environment secrets и approval gate. При необходимости можно добавить `environment: production` в job `deploy` и перенести secrets туда. В текущем репозитории `main` защищена обязательными PR/CI, в том числе для администратора; автоматического merge нет. Опубликованные релизы immutable.

## 5. Первый ручной деплой, затем автоматический

`Actions → Release and deploy → Run workflow`: ветка **main**, включить `deploy`. Это повторный запуск выпуска текущего merge commit; версия уже должна находиться в `VERSION`, commit — происходить из PR. Или:

```bash
gh workflow run release.yml --repo angrydish/reels-bot --ref main -f deploy=true
```

Дождись зелёного deploy, проверь `/status` и тестовую ссылку в Telegram. После этого:

```bash
gh variable set AUTO_DEPLOY --repo angrydish/reels-bot --body true
```

Теперь merge PR в `main` выпускает версию и обновляет сервер только после успешной публикации полного релиза. Вернуть `false` — отключить автодеплой, сохранив CI и релизы. Ручной запуск без `deploy=true` сервер не трогает.

Есть короткая остановка единственного экземпляра, **zero-downtime не обещается**. Очередь в памяти при обновлении теряется; исходная ссылка остаётся, её нужно отправить снова.

## Состояние и обслуживание

После перехода **активные настройки и данные находятся в `/opt/reels-bot`**: `.env`, `data/`, `secrets/`, резервные копии в `backups/`. Старый `/root/reels-bot` оставлен как исходный каталог и дополнительная копия. Не запускай из него прежний `docker compose up`: это может заменить production-контейнер старой конфигурацией. Изменения `.env` и cookies делаются в `/opt/reels-bot`, а код обновляется через CI.

На VPS от администратора:

```bash
sudo cat /opt/reels-bot/.deployment/current.json
docker ps --filter label=com.docker.compose.project=reels-bot
docker stats --no-stream
```

В состоянии — digest релиза, предыдущий image ID и путь снимка, без токенов. Не публикуй полный `docker inspect`: `.Config.Env` содержит секреты.

Для production Compose нужен образ, а старый `compose.yaml` со сборкой больше не используется:

```bash
IMAGE=$(sudo python3 -c 'import json; print(json.load(open("/opt/reels-bot/.deployment/current.json"))["image"])')
sudo env BOT_IMAGE="$IMAGE" docker compose --project-directory /opt/reels-bot \
  --project-name reels-bot -f /opt/reels-bot/compose.prod.yaml logs --tail=100 bot
```

Ручной откат: сначала выключить `AUTO_DEPLOY`, убедиться, что прежний образ существует, затем:

```bash
PREVIOUS=$(sudo python3 -c 'import json; print(json.load(open("/opt/reels-bot/.deployment/current.json"))["previous_image"] or "")')
test -n "$PREVIOUS" && sudo env BOT_IMAGE="$PREVIOUS" docker compose --project-directory /opt/reels-bot \
  --project-name reels-bot -f /opt/reels-bot/compose.prod.yaml up -d --no-build --pull never --force-recreate bot
```

**Откат образа не является откатом SQLite.** Несовместимая будущая миграция потребует отдельного восстановления снимка с сохранением нынешней базы. Неверный `.env` или общую недоступность Telegram откат тоже не исправит.

### Хранение образов и свободное место

После успешного деплоя скрипт сохраняет **текущий образ и предыдущий отличный от него** для rollback, а остальные автоматически удаляет только по точным digest-ссылкам `ghcr.io/angrydish/reels-bot@sha256:…`, с проверкой source label этого проекта. Повторная установка той же версии не теряет прежний rollback slot.

Очистка не трогает образы любых существующих контейнеров, включая остановленные, чужие репозитории, ручные теги и неоднозначные дополнительные ссылки на образ. Она не использует `--force`, глобальный `docker system/image prune`, удаление контейнеров/volumes или перезапуск Docker. Используется `docker image rm --no-prune` для конкретной ссылки. В sandbox-тестах очистка production-образов отключена. При ошибке инвентаризации очистка прекращается; при отказе Docker образ остаётся для ручного разбора, успешный деплой не откатывается.

Политика работает на VPS, а не в GHCR: опубликованные релизы и registry-версии остаются доступными. Резервные копии SQLite автоматически не удаляются. Если нужен откат дальше одной предыдущей версии, образ придётся скачать заново по `release.json` соответствующего GitHub Release.

`docker images` показывает размер образа **с общими слоями**: несколько строк по 1,05 ГБ не означают столько же отдельных гигабайт на диске. Удаление старой версии, разделяющей базовые слои с текущей, освобождает лишь уникальные данные. Реальную разницу смотри по `df -h /`, а не сумме строк списка образов. При нехватке места перед pull скрипт отказывается от обновления, не удаляя чужие данные.

Изменения `deploy/deploy.py` в Git сами по себе не заменяют привилегированный entrypoint VPS: после PR/CI администратор отдельно устанавливает проверенную версию `/usr/local/sbin/reels-bot-deploy`. Текущая VPS обновлена на вариант с retention; это не требует перезапуска бота или Docker.

Docker **не перезапускает контейнер только из-за `unhealthy`**. При деплое это вызывает откат; в обычной работе — диагностический статус. `restart: unless-stopped` поднимает завершившийся процесс, но не лечит сетевые ограничения Instagram.

## Состояние подключения

На текущей VPS ранее был настроен SSH-деплой, затем проект перешёл на ручную установку через `./update.sh`. История проверок — в [VERIFICATION.md](VERIFICATION.md).

Для нового сервера сначала нужны адрес, SSH-порт и архитектура, затем подготовка entrypoint, ключа и secrets по инструкции выше. Не применяй команды первоначального переноса повторно поверх работающего `/opt/reels-bot`.
