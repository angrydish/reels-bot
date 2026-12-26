# Установка, обновление и откат на VPS

После слияния PR в `main` GitHub Actions публикует три образа в GHCR и [GitHub Release](https://github.com/angrydish/reels-bot/releases). Дождись завершения выпуска. По умолчанию VPS обновляется вручную.

## Установка из клона

Для новой установки выполни [быстрый запуск](../README.md#быстрый-запуск). С версии 2.6.0 копировать служебные файлы в корень клона не нужно. Если бот уже работает, обновляй его в прежнем каталоге: новый клон с одним `.env` не содержит базы, cookies, сертификатов и истории отката.

**Обновление готовых образов** в существующем клоне на `main` (Linux amd64, Compose 2.24.4+):

```bash
cd /opt/reels-bot
git pull --ff-only
docker compose up -d --pull always --no-build
docker compose ps
```

`git pull` обновляет файлы проекта, включая конфигурацию Compose. Команда `up` скачивает образы и применяет изменения без сборки на сервере. Отдельный `docker compose pull` только скачивает образы. Для публичных пакетов вход в GHCR не нужен. При `VIDIK_ENABLED=false` запускается только бот, при `true` — все три сервиса.

| Сервис | Пакет GHCR | Теги |
|---|---|---|
| `bot` | `ghcr.io/angrydish/reels-bot` | `latest`, `vX.Y.Z` |
| `web` | `ghcr.io/angrydish/reels-bot-web` | `latest`, `vX.Y.Z` |
| `caddy` | `ghcr.io/angrydish/reels-bot-caddy` | `latest`, `vX.Y.Z` |

**Сборка из исходников:** вместо строки `up` используй `docker compose up -d --build --pull never`. Docker может скачать базовые образы для сборки. На маломощном VPS предпочтительнее готовые образы.

Сборка и загрузка заменяют одни и те же локальные теги `latest`. Обычный `up` может запросить `latest` в реестре. Для применения настроек с текущими локальными образами используй `docker compose up -d --no-build --pull never`. Для отключения Mini App сначала выполни `docker compose down` со старым `.env`, затем выставь `VIDIK_ENABLED=false` и запусти снова. После замены токена бота пересоздай все сервисы с `--force-recreate`.

Compose не создаёт резервную копию и не записывает состояние для `./update.sh rollback`. Не запускай второй экземпляр с тем же токеном.

## Резервная копия данных

В клоне с работающим Compose останови сервисы на время копирования: при включённой Mini App в SQLite пишут **и бот, и Web**.

```bash
docker compose stop
mkdir -p -m 700 backups
cp -a data "backups/data-$(date -u +%Y%m%dT%H%M%SZ)"
docker compose start
```

Скопируй также `.env` и `secrets/` в защищённое хранилище. Сертификаты Caddy лежат в Docker-томах, не в `data/`. Не используй `down -v`. Каталог `media-cache/` можно восстановить по мере просмотра. Проверяй размер `backups/` отдельно: лимит кэша на резервные копии не действует.

Перед первым переходом со старой версии дождись пустой очереди в `/status`. С 2.12.0 бот восстанавливает принятые задания из SQLite. При возврате на старую версию она их не обработает; обновляй бот и Web вместе. Не подменяй рабочую базу старой копией при обычном откате: в снимке могут быть ещё не выполненные на момент копирования задания, которые с тех пор уже отправлены.

При старте бот убирает оставшиеся после сбоя собственные каталоги `vidik-job-*` с маркером и без активной блокировки. Старые `reels-*` стоит проверить отдельно при остановленном боте: там могли остаться временные копии cookies. Не очищай весь `tmp/`.

После смены `BOT_TOKEN` в установке из клона пересоздай бот и Web вместе (`docker compose up -d --force-recreate --no-build --pull never bot web` при включённой Mini App). Web читает токен при запуске. Заново открой Mini App через меню бота.

## Установка конкретной версии

Для установки с автоматической копией `data/`, проверкой запуска и откатом используй `./update.sh` из клона или комплекта релиза. Нужны Linux amd64, Python 3.10+, Docker с Buildx и Compose, минимум 2 ГиБ свободного места перед скачиванием. Утилита использует имя проекта `reels-bot`. Для Mini App сначала [настрой `.env` и DuckDNS](MINIAPP.md#как-включить).

1. Обнови файлы проекта до нужного релиза. В клоне используется `deploy/compose.prod.yaml`. Если в корне остался `compose.prod.yaml` от старой установки, обновлятор отдаёт ему приоритет.
2. Выполни команду с версией и digest бота из GitHub Release. Короткая форма `./update.sh X.Y.Z` сама разрешает теги через GHCR, без сверки с релизом. Замени `X.Y.Z` номером версии без `v`. Для выпусков до 2.7.0 утилита знает прежние теги `vX.Y.Z-web` и `vX.Y.Z-caddy`.
3. Проверь `./update.sh status` и `/status` в Telegram. Для Mini App проверь `/health` по HTTPS (`mode: live`).

Утилита скачивает образы до остановки сервисов, проверяет их метаданные, останавливает процессы записи, копирует `data/`, запускает бота, затем Web и Caddy, если они включены. При ошибке запуска пытается вернуть предыдущие образы. Повторный запуск с уже установленной версией может пропустить обновление.

**Откат:** `./update.sh rollback` использует предыдущие локальные образы без скачивания. При `Rollback: no matching local record` подтверждённого отката нет. Так бывает после обычного `docker compose up`. Откат не восстанавливает `.env` или SQLite поверх новых данных.

### На уже настроенной VPS

Если установка **без клона**, распакуй `reels-bot-vX.Y.Z-deploy.tar.gz` из GitHub Release в отдельный временный каталог. Из распакованного каталога с `update.sh` скопируй только утилиту и Compose под владельцем установки:

```bash
install -d -m 700 /opt/reels-bot/deploy
install -m 600 deploy/deploy.py deploy/update.py /opt/reels-bot/deploy/
install -m 700 update.sh /opt/reels-bot/
if test -f /opt/reels-bot/compose.prod.yaml; then
  install -m 600 deploy/compose.prod.yaml /opt/reels-bot/compose.prod.yaml
else
  install -m 600 deploy/compose.prod.yaml /opt/reels-bot/deploy/compose.prod.yaml
fi
cd /opt/reels-bot
```

Затем выполни команду из релиза. Сохрани локальные правки Compose до замены файла. Не распаковывай комплект поверх рабочего каталога.

## Резервный выпуск без GitHub Actions

### На компьютере (Linux/WSL, Git, Python 3, Docker с Buildx и Compose, GitHub CLI)

Один раз: `docker login ghcr.io -u angrydish` с classic PAT `write:packages` через запрос пароля. Для GitHub Release используется отдельная авторизация `gh auth login` с доступом к репозиторию. Если `gh` уже авторизован, но не видит пакет, выполни `gh auth refresh -h github.com -s read:packages`. Секреты в репозитории и аргументах команд не нужны.

1. В ветке обнови `VERSION` и `CHANGELOG.md`, сделай коммит с Conventional Commit заголовком. `./release.sh --check` на чистой ветке собирает Linux/amd64 из `git archive`, проверяет метаданные, запускает тесты с лимитами и пробный запуск/откат в отдельном проекте без сети. Обращения к Docker Hub и источникам зависимостей при сборке возможны.
2. После squash merge PR в `main` выполни на ПК:

```bash
git switch main
git pull --ff-only origin main
./release.sh
```

Скрипт проверяет актуальность `main`, связь с PR, видимость репозитория и трёх пакетов, а также включённые immutable releases. Публичные пакеты разрешены только для публичного репозитория. При повторном запуске существующий образ скачивается и заново проверяется, чужой commit под тем же тегом отклоняется. Запускай публикацию с одного ПК; не включай параллельно release workflow. Публикация не перезапускает VPS.

## Дополнительная автоматизация: SSH-деплой через Actions (выключен)

**Только для отдельной установки бота без Mini App.** Команды ниже относятся к опциональному SSH-деплою. Для обычного Compose и `update.sh` настраивать SSH-доступ GitHub к VPS не требуется. При `VIDIK_ENABLED=true`, наличии `miniapp.path` или `.deployment/bot_token` серверный обработчик отклонит запрос.

- CI проверяет pull request в `main` и поддерживает ручной запуск на рабочей ветке. После merge в `main` отдельный `Release and deploy` проверяет происхождение commit из PR, версию/changelog, собирает и тестирует все образы, публикует релиз и при включённом автодеплое запускает deployment. На PR нет публикации и серверных secrets. Прямой push в `main` запрещён защитой ветки и дополнительно не принимается release workflow.
- Сборка выполняется **на GitHub**, не на VPS. Тесты идут при 1 CPU / 384 МиБ, без сети, с read-only rootfs; есть настоящие FFmpeg-проверки и отдельный Docker smoke-тест деплоя/отката в одноразовом проекте.
- На VPS передаётся неизменяемый `ghcr.io/angrydish/reels-bot@sha256:…`. Видимость пакетов проверяется до и после публикации.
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
- Docker Engine, Docker Compose 2.24.4+, Python 3.10+, sudo, OpenSSH.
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

BOT_TOKEN, cookies и `.env` в GitHub не нужны. GHCR использует автоматический `GITHUB_TOKEN`. У репозитория должен быть Actions-доступ к пакетам. Публикация из приватного репозитория в публичный пакет запрещена.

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

В клоне с обычным Compose:

```bash
docker compose ps
docker compose logs --tail=100 bot
docker compose stats --no-stream
```

Для установки через `update.sh` проверь `./update.sh status`. В `.deployment/current.json` записаны образ релиза, предыдущий image ID и путь снимка. Не публикуй полный `docker inspect`: `.Config.Env` содержит секреты.

Только для **SSH-деплоя бота** с `compose.prod.yaml` в корне: перед ручным откатом выключи `AUTO_DEPLOY` и убедись, что прежний образ существует. Для обновлятора используй `./update.sh rollback`.

```bash
PREVIOUS=$(sudo python3 -c 'import json; print(json.load(open("/opt/reels-bot/.deployment/current.json"))["previous_image"] or "")')
test -n "$PREVIOUS" && sudo env BOT_IMAGE="$PREVIOUS" docker compose --project-directory /opt/reels-bot \
  --project-name reels-bot -f /opt/reels-bot/compose.prod.yaml up -d --no-build --pull never --force-recreate bot
```

**Откат образа не является откатом SQLite.** Несовместимая будущая миграция потребует отдельного восстановления снимка с сохранением нынешней базы. Неверный `.env` или общую недоступность Telegram откат тоже не исправит.

### Хранение образов и свободное место

После успешного деплоя через `update.sh` или SSH скрипт сохраняет текущий и предыдущий образы бота, а устаревшие удаляет только по точным digest-ссылкам `ghcr.io/angrydish/reels-bot@sha256:…`, с проверкой source label этого проекта. На обычный `docker compose up` и отдельные пакеты Web и Caddy эта очистка не распространяется.

Очистка не трогает образы любых существующих контейнеров, включая остановленные, чужие репозитории, ручные теги и неоднозначные дополнительные ссылки на образ. Она не использует `--force`, глобальный `docker system/image prune`, удаление контейнеров/volumes или перезапуск Docker. Используется `docker image rm --no-prune` для конкретной ссылки. В sandbox-тестах очистка production-образов отключена. При ошибке инвентаризации очистка прекращается; при отказе Docker образ остаётся для ручного разбора, успешный деплой не откатывается.

Политика работает на VPS, а не в GHCR: опубликованные релизы и registry-версии остаются доступными. Резервные копии SQLite автоматически не удаляются. Если нужен откат дальше одной предыдущей версии, образ придётся скачать заново по `release.json` соответствующего GitHub Release.

`docker images` показывает размер образа **с общими слоями**: несколько строк по 1,05 ГБ не означают столько же отдельных гигабайт на диске. Удаление старой версии, разделяющей базовые слои с текущей, освобождает лишь уникальные данные. Реальную разницу смотри по `df -h /`, а не сумме строк списка образов. При нехватке места перед pull скрипт отказывается от обновления, не удаляя чужие данные.

При SSH-деплое изменения `deploy/deploy.py` в Git сами по себе не заменяют привилегированный entrypoint VPS: администратор отдельно устанавливает проверенную версию `/usr/local/sbin/reels-bot-deploy`.

Docker **не перезапускает контейнер только из-за `unhealthy`**. При деплое это вызывает откат; в обычной работе — диагностический статус. `restart: unless-stopped` поднимает завершившийся процесс, но не лечит сетевые ограничения Instagram.
