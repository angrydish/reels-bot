# Разработка и выпуск релизов

## Рабочий цикл

```text
feat/* или fix/* → push → pull request → обязательные проверки CI
                                              ↓ squash merge
                                             main
                                              ↓
                    проверка merge → сборка и тесты точного образа
                                              ↓
                    три образа GHCR :vX.Y.Z и :latest → GitHub Release
                                              ↓
                    ручное обновление через Compose или ./update.sh X.Y.Z
```

**В `main` напрямую не пушим**, в том числе администратор. Слияние выполняется вручную после зелёных проверок. Изменения кода и конфигурации вносим через PR.

## 1. Отдельная ветка

Перед первым коммитом скопируй свой адрес `noreply` из [GitHub → Emails](https://github.com/settings/emails) и задай его командой `git config --local user.email "АДРЕС_ИЗ_GITHUB"`. Проверь автора и коммитера через `git var GIT_AUTHOR_IDENT` и `git var GIT_COMMITTER_IDENT`.

Перед отправкой ветки выполни `python3 tools/check_privacy.py origin/main..HEAD` и `gitleaks git --redact=100 --log-opts=origin/main..HEAD`. CI проверяет адреса автора, коммитера и соавторов, изменения в ветке и текущие файлы. Проверка на GitHub запускается уже после отправки коммитов.

```bash
git switch main
git pull --ff-only
git switch -c feat/my-feature
```

Для исправлений используй `fix/...`, для инфраструктуры — `ci/...` или `chore/...`. Не создавай PR из самой `main`.

## 2. Код, версия и changelog в одном PR

`VERSION` — единственный источник номера версии, без префикса `v`. Каждый PR добавляет **ровно один** следующий релиз:

| Изменение | Пример | Заголовок PR |
| --- | --- | --- |
| Исправление, зависимости, документация, CI | `1.0.0 → 1.0.1` | `fix: ...`, `build: ...`, `docs: ...`, `ci: ...` |
| Новая обратно совместимая возможность | `1.0.0 → 1.1.0` | `feat: ...` |
| Несовместимое изменение | `1.0.0 → 2.0.0` | `feat!: ...` или `fix(api)!: ...` |

Заголовки PR и коммитов — Conventional Commits. Разрешены `feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `build`, `ci`, `chore`, `revert`; scope необязателен. `[skip ci]` в заголовке PR запрещён. Не используй prerelease/build-суффиксы: текущий pipeline выпускает только стабильные версии.

В начало `CHANGELOG.md`, после вводного текста, добавь раздел:

```markdown
## [1.0.1] - 2026-11-04

### Исправлено
- Кратко и по-человечески: что изменилось для пользователя.
```

Первый раздел должен совпадать с `VERSION`; предыдущие записи не переписываются. Нужен настоящий текст, не `TODO`/`TBD`. Если другой PR уже выпустил выбранную версию, обнови ветку от `main`, выбери следующий номер и исправь changelog. Это касается и Dependabot: добавь номер и запись перед merge его PR.

## 3. Проверки и PR

```bash
python3 tools/release.py policy --base "$(git merge-base HEAD origin/main)" --title 'fix: describe the change'
docker build -t reels-bot:ci .
docker run --rm --network none --memory=384m --cpus=1 --pids-limit=64 \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --mount type=volume,destination=/tmp \
  -v "$PWD/tests:/app/tests:ro" -v "$PWD/deploy:/app/deploy:ro" -v "$PWD/tools:/app/tools:ro" \
  reels-bot:ci python -m unittest discover -s tests -v
python3 tests/deploy_smoke.py reels-bot:ci
python3 tests/miniapp_smoke.py reels-bot:ci
bash tools/miniapp.sh
```

CI запускается при открытии и обновлении PR в `main`, без дублирующего запуска на push. До открытия PR полный прогон можно запустить вручную через Actions → CI → Run workflow на своей ветке. На PR нет публикации пакета и серверных secrets. Для merge обязательны `PR policy` и `Tests (1 CPU, 384 MiB)`, актуальная база `main` и закрытые обсуждения. Используется только **Squash and merge**: один PR — один коммит в `main`. После merge рабочая ветка удаляется автоматически.

`PR policy` проверяет версию, заголовок, историю, секреты, workflow и правила выбора тестов. При редактировании заголовка или описания PR запускается только эта проверка в отдельном workflow. Проверка кода `CI` запускается при открытии, повторном открытии PR и новых коммитах. Если перевёл PR с другой базовой ветки на `main`, переоткрой его для запуска `CI`.

`tools/ci_scope.py` сравнивает итоговое дерево с базой PR. Для нескольких изменений проверки объединяются:

| Изменение | Проверки сверх `PR policy` |
|---|---|
| Документация, `VERSION`, `CHANGELOG.md` | Без Docker |
| Логика бота, загрузчики | Тесты бота в Docker |
| Web или Caddy | Соответствующий компонент, для Web также Chromium |
| Общий код кэша, MTProto или SQLite, используемый в тестах Web | Бот и Web |
| Установка, запуск, healthcheck, сценарии отката | Включая установку и откат бота отдельно и с Mini App |
| Изменения CI, Dockerfile, Compose, зависимостей или неизвестных путей | Полный набор |

Независимые задания идут параллельно. Итоговый `Tests (1 CPU, 384 MiB)` сверяет их результаты с планом. Браузерный тест запускает собранный Web с тестовыми ответами API, проверяя звук, предзагрузку, историю и просмотр при свайпе. Для локального запуска нужны Node.js ≥20, Chromium и Web в режиме demo:

```bash
npm ci --prefix tests/browser --ignore-scripts
container=$(docker run --rm -d -p 127.0.0.1::8000 "ghcr.io/angrydish/reels-bot-web:v$(cat VERSION)")
export WEB_ORIGIN="http://$(docker port "$container" 8000/tcp)"
curl --retry 8 --retry-connrefused --retry-all-errors --retry-delay 1 -fsS "$WEB_ORIGIN/health"
CHROME_BIN="$(command -v google-chrome)" node tests/browser/feed.cjs
docker stop "$container"
```

## 4. Что происходит после merge

`Release and deploy` проверяет, что commit пришёл из слитого PR, сверяет версию и changelog. Каждый выпуск тестирует три публикуемых образа. Сценарии установки и отката после merge повторяются только при включённом автодеплое или ручном запуске workflow. Chromium запускается в CI для изменений, требующих проверки Web.

Затем:

1. Публикуются [три пакета GHCR](DEPLOYMENT.md#установка-из-клона) с тегом `vX.Y.Z`. После проверки всех трёх `tools/promote.sh` переводит `latest` на соответствующие digest. OCI labels содержат версию, commit SHA и исходный репозиторий.
2. Git-тег `vX.Y.Z` создаётся **на merge commit**, не на текущий случайный HEAD.
3. Создаётся draft GitHub Release с changelog и файлами: `CHANGELOG.md`, `release.json`, `reels-bot-vX.Y.Z-deploy.tar.gz`, `SHA256SUMS`. Комплект собирается по allowlist и не содержит `.env`, cookies, базы или SSH-ключей. GitHub отдельно предоставляет архивы исходников по тегу.
4. Только после загрузки файлов draft публикуется. Включены **immutable releases**: опубликованные Git-тег и файлы фиксируются. Pipeline не заменяет версионные теги образов.
5. По умолчанию VPS обновляется вручную. Опциональный SSH-деплой при `AUTO_DEPLOY=true` передаёт digest **только бота**. Для установки с Mini App он не подходит.

Release и deployment — разные результаты: релиз может быть опубликован, но не установлен из-за нехватки диска или проваленного healthcheck. В этом случае Actions красный, статус deployment — failure, прежний образ возвращается без отката базы. Не удаляй релиз и не перевешивай тег ради повторной попытки.

## Повторный запуск и восстановление

- Исправить ошибку pipeline для уже неизменённого commit: **Re-run failed jobs** в Actions. Для текущего `main` также доступен ручной `Release and deploy`; без галочки `deploy` сервер не трогается.
- Если образ этой версии уже существует, он скачивается по digest, проверяются version/revision labels и заново выполняются тесты. Новая сборка поверх него не публикуется.
- Незавершённая загрузка файлов продолжается с проверкой SHA256. Существующие отличающиеся файлы или тег другого commit приводят к отказу, а не к перезаписи.
- Изменение кода, даже для исправления неудачного релиза, — **новая ветка, PR и новая версия**.
- Ручной откат образа и обслуживание сервера: [DEPLOYMENT.md](DEPLOYMENT.md). Удаление/перезапись данных не являются частью обычного rollback.

Workflow сериализован. При большом числе быстрых merge GitHub может заменить ожидающий запуск более новым; `CHANGELOG.md` сохраняет все записи, а следующий выпуск содержит полную историю. Не обещается отдельный deployment каждой промежуточной версии: на VPS нужна самая новая проверенная версия.
