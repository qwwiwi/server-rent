# Установка на Mac

Mac держит диспетчера и смотрителя, а проверки идут на арендованном сервере. Команды можно вставлять в терминал как есть: все блоки, кроме шага 1 и отмеченных словом «пример», проходит тест `tests/test_install_mac.py` в поддельной домашней папке, с поддельными поставщиком, ssh и launchctl. Что на настоящих ещё не проверено – в конце.

## Что нужно заранее

- Python 3.11 или новее командой `python3` из `/opt/homebrew/bin` или `/usr/local/bin` (Homebrew). Системный python3 слишком стар.
- git и ssh – те, что есть в macOS.
- Репозиторий в папке `~/server-rent`.
- Проекты и папка заданий лежат не в «Документах», не на рабочем столе, не в «Загрузках» и не на внешнем диске: туда macOS не пускает задания launchd без отдельного разрешения.
- Mac не засыпает: во сне смотритель не работает, и сервер некому удалить. Проверьте `pmset -g | grep sleep` – у компьютера, который стоит без присмотра, должно быть `sleep 0`.
- В системе есть вход под вашим пользователем: задания launchd ниже живут в его графическом сеансе. После перезагрузки без входа они не запустятся; включите автоматический вход или войдите сами.

## Что положить руками

Этих вещей нет в репозитории, и агент их не создаёт и не читает.

| Что | Куда |
|---|---|
| Ключ API поставщика: строка `SERVERSPACE_API_KEY=` и ключ | `~/.config/buildbox/provider.env`, права 600 |
| Отдельный ключ ssh только для этих серверов (команда – в шаге 2) | `~/.ssh/id_buildbox` |
| Его открытая часть, `~/.ssh/id_buildbox.pub` | в кабинет поставщика; имя – то же, что `ssh_key_name` в настройке |
| Свои значения в настройке (шаг 3) | `~/.config/buildbox/config.toml` |

Если на том же счёте поставщика серверы держит другой ваш компьютер, у этого Mac должны быть свои `name_prefix`, ключ ssh и `ssh_key_name`.

## Если на этом Mac уже стоит прежняя версия

Сначала выведите её из работы по этому разделу, потом ставьте новую с шага 1. Новую установку поверх работающей не делайте: задания launchd с теми же именами не загрузятся, а диспетчер, остановленный посреди заказа, оставит платный сервер без номера, и удалять его придётся руками. До пункта 5 не трогайте `config.toml`, `provider.env` и прежнюю папку с кодом.

Прежние задания launchd и папку видно в их файлах:

<!-- test: old-find -->
```bash
grep -l "scripts/buildbox.py" ~/Library/LaunchAgents/*.plist
grep -h -A 1 "<key>Label</key>" $(grep -l "scripts/buildbox.py" ~/Library/LaunchAgents/*.plist)
grep -h "scripts/buildbox.py" ~/Library/LaunchAgents/*.plist
```

Впишите найденное – прежнюю папку и имена (`Label`) диспетчера и смотрителя. Дальше всё в одном окне терминала:

<!-- test: old-names -->
```bash
old=~/old-server-rent
old_daemon=com.example.buildboxd
old_reaper=com.example.buildbox-reap
```

1. **Нет ли заказа в пути.** Повторяйте, пока не останется строк с `ORDERING` и `PROVISIONING`:

   <!-- test: old-show -->
   ```bash
   python3 "$old/scripts/buildbox.py" show
   ```

2. **Остановите только диспетчера.** Смотритель должен работать: он удаляет серверы.

   <!-- test: old-stop-daemon -->
   ```bash
   launchctl bootout gui/$UID/$old_daemon
   python3 "$old/scripts/buildbox.py" show
   ```

   Если между двумя командами успел начаться новый заказ, `show` снова покажет `ORDERING` или `PROVISIONING`. Ничего не делайте: через 30–40 минут прежний смотритель удалит сервер или отметит заказ как `LOST`.

3. **Дождитесь, пока прежний смотритель удалит серверы.** Повторяйте `show` раз в несколько минут, пока он не напишет `no server in the ledger`. Запись `LOST` сама не уйдёт: найдите сервер с этим именем в кабинете поставщика, удалите его там, если он есть, и освободите место – пример:

   ```bash
   python3 "$old/scripts/buildbox.py" clear ИМЯ
   ```

   Сверьтесь с кабинетом: каждый оставшийся сервер должен принадлежать другому вашему компьютеру.

4. **Только теперь остановите прежнего смотрителя** и уберите оба файла, иначе прежние задания вернутся при следующем входе. Файлы не удаляются, а откладываются. Если они называются не так, как задания, возьмите имена из первой команды раздела:

   <!-- test: old-stop-reaper -->
   ```bash
   launchctl bootout gui/$UID/$old_reaper
   mkdir -p ~/.config/buildbox/old-launchd
   mv ~/Library/LaunchAgents/$old_daemon.plist ~/Library/LaunchAgents/$old_reaper.plist ~/.config/buildbox/old-launchd/
   ```

5. **Поставьте новую версию** с шага 1. Если прежняя лежала в той же папке `~/server-rent`, обновляйте код только сейчас. Настройка, ключ API и ключ ssh остаются на местах, шаг 2 их не перезапишет; строки из шага 3 впишите в свой `config.toml` сами.

Что сохранить:

- **Папку состояния** `~/.local/state/buildbox`, прежде всего `ledger.json` и `orders.jsonl`: по ним видно, какие серверы заказал этот Mac. Такой сервер остаётся своим и после смены `name_prefix`. Если в прежней настройке была своя `state_dir`, оставьте эту строку.
- **Ключ подписи** `~/.config/buildbox/stamp.key` (или файл из `stamp_key_file`): без него прежние зелёные проверки не подтвердятся.

Другую папку состояния берите, только когда в прежней `show` пишет `no server in the ledger`. Пока там есть хоть одна запись, прежний смотритель должен работать с прежней папкой.

## 1. Проверка репозитория

Ничего не заказывает и не ставит:

```bash
cd ~/server-rent && bash scripts/check.sh
```

## 2. Папки и ключ ssh

<!-- test: folders -->
```bash
mkdir -p ~/.config/buildbox/worktrees ~/.local/state/buildbox ~/Library/LaunchAgents ~/.ssh
chmod 700 ~/.config/buildbox ~/.local/state/buildbox ~/.ssh
[ -e ~/.config/buildbox/config.toml ] || cp ~/server-rent/config.example.toml ~/.config/buildbox/config.toml
[ -e ~/.config/buildbox/provider.env ] || touch ~/.config/buildbox/provider.env
chmod 600 ~/.config/buildbox/config.toml ~/.config/buildbox/provider.env
[ -e ~/.ssh/id_buildbox ] || ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/id_buildbox -C buildbox
```

Теперь впишите ключ API в `provider.env` и добавьте `~/.ssh/id_buildbox.pub` в кабинет поставщика.

## 3. Настройка

В `~/.config/buildbox/config.toml` проверьте эти строки. Примеры проектов `/path/to/…` замените своими.

<!-- test: config -->
```toml
ssh_key = "~/.ssh/id_buildbox"
ssh_key_name = "mac-buildbox"
name_prefix = "mac-build-"
neighbour_prefixes = ["rent-build-"]
playwright_cache = "~/.cache/ms-playwright-linux"

[[job_roots]]
path = "/path/to/agent-jobs"
pattern = "jobs/*/work"

[repos."/path/to/my-python-app"]
project = "my-python-app"
checks = ["python-full"]
```

- Строки без своей таблицы (`ssh_key`, `name_prefix` и другие) должны стоять выше первой строки в квадратных скобках: в TOML всё, что ниже, относится к этой таблице. Неизвестный ключ или ключ не на своём месте – ошибка: команды, диспетчер и смотритель не запустятся и напишут, что это за ключ и где ему место.
- `name_prefix` – начало имени серверов этого Mac, `neighbour_prefixes` – префиксы других ваших компьютеров на том же счёте. Их серверы не удаляются, не занимают места в пределе и не вызывают предупреждений. Сервер, который заказал этот Mac, остаётся своим при любом префиксе.
- `job_roots` – папка, где agent-jobs создаёт задания. Задание получает рабочую копию `<path>/jobs/<номер>/work`.
- `[repos."…"]` – основной репозиторий, от которого сделаны рабочие копии: первая строка `git worktree list`.
- Для `python-full` посмотрите ещё `box/python-full.json`: команда установки зависимостей и необязательная команда после `scripts/check.sh`.

## 4. Браузеры для Linux

Нужны, если тесты открывают браузер. С московской площадки они не скачиваются, поэтому их скачивает Mac и отправляет на каждый новый сервер. Playwright должен быть уже установлен в проекте (`.venv` или `node_modules`). Пример:

```bash
python3 ~/server-rent/scripts/linux_browsers.py ~/projects/my-python-app
```

Повторите после обновления Playwright. Кэш, который Playwright на macOS создаёт сам, не подходит: там браузеры для macOS. Такой кэш не отправляется, а `show` об этом предупреждает.

## 5. Смотритель и диспетчер

<!-- test: start -->
```bash
for name in buildbox-reap buildboxd; do
  plist=~/Library/LaunchAgents/com.example.$name.plist
  sed -e "s|__HOME__|$HOME|g" -e "s|__REPO__|$HOME/server-rent|g" ~/server-rent/launchd/com.example.$name.plist > "$plist"
  launchctl bootstrap gui/$UID "$plist"
done
```

Ответ `Bootstrap failed: 5` обычно значит, что задание с таким именем уже загружено, и работает оно, а не новое. Первая команда шага 6 покажет, из какой оно папки:

- **из другой папки** – это прежняя установка. Её папку и имена заданий покажет `launchctl print gui/$UID/com.example.buildboxd`: файлы в `~/Library/LaunchAgents` этот шаг уже переписал. Пройдите раздел «Если на этом Mac уже стоит прежняя версия», потом повторите этот шаг;
- **из `~/server-rent`** – это ваша же установка. Чтобы загрузить задания заново, дождитесь, пока `show` напишет `no server in the ledger`, выгрузите оба и повторите этот шаг:

  <!-- test: unload-both -->
  ```bash
  launchctl bootout gui/$UID/com.example.buildboxd
  launchctl bootout gui/$UID/com.example.buildbox-reap
  ```

## 6. Проверка

Сначала – что загружены задания из новой папки, а не прежние с теми же именами. `launchctl print` показывает то, что действительно загружено, а не файл на диске:

<!-- test: check-folder -->
```bash
for name in buildbox-reap buildboxd; do
  launchctl print gui/$UID/com.example.$name | grep -F "$HOME/server-rent/scripts/buildbox.py" || echo "com.example.$name: НЕ из ~/server-rent"
done
grep -l "scripts/buildbox.py" ~/Library/LaunchAgents/*.plist
```

Должно быть два раза `…/server-rent/scripts/buildbox.py` и ровно два файла: `com.example.buildbox-reap.plist` и `com.example.buildboxd.plist`. Строка «НЕ из ~/server-rent» значит, что работает прежняя установка или задание не загружено, а лишний файл – что прежняя вернётся при следующем входе. В обоих случаях вернитесь к разделу «Если на этом Mac уже стоит прежняя версия»: следующие строки ничего не скажут о новой установке.

<!-- test: check -->
```bash
launchctl print gui/$UID/com.example.buildbox-reap | grep "last exit code"
launchctl print gui/$UID/com.example.buildboxd | grep "state ="
python3 ~/server-rent/scripts/buildbox.py show
```

Должно быть: `last exit code = 0`, `state = running`, а `show` завершается с кодом 0 и пишет, когда смотритель работал последний раз, и остаток на счёте. `show` только читает: ничего не заказывает. Журналы – `~/.local/state/buildbox/reap.log` и `daemon.log`.

**Со следующего шага тратятся деньги.** Первый запрос лучше сделать самому – из любой рабочей копии задания:

<!-- test: ask -->
```bash
python3 ~/server-rent/tools/remote-check.py python-full --wait 540
```

Код 76 – проверка ещё идёт, повторите ту же команду. Код 75 – сервера нет, причина напечатана; проверяйте как обычно, у себя. После первого раза загляните в кабинет поставщика и убедитесь, что через 10–15 минут простоя сервера нет.

## Обновление

Обновляйте, когда `show` пишет `no server in the ledger`. Порядок важен: остановить диспетчера, обновить код, запустить. Старый диспетчер держит прежний код в памяти и не поймёт записей нового; смотритель берёт новый код сам.

<!-- test: stop-to-update -->
```bash
launchctl bootout gui/$UID/com.example.buildboxd
python3 ~/server-rent/scripts/buildbox.py show
```

Если `show` теперь показывает сервер, заказ успел начаться перед остановкой. Дождитесь снова `no server in the ledger`: удалит его смотритель. Потом обновите папку, пример:

```bash
git -C ~/server-rent pull --ff-only
```

<!-- test: start-again -->
```bash
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.example.buildboxd.plist
```

**Изменение `config.toml`** – в том же порядке и тоже только при пустом журнале: дождитесь `no server in the ledger`, остановите диспетчера, проверьте `show` ещё раз, измените файл, выполните `show` и запустите диспетчера. Перезапуск посреди заказа обрывает его: остаётся платный сервер без записанного номера, и смотритель его не удалит, а только предупредит. Смотритель читает настройку при каждом запуске, поэтому ошибка в ней останавливает и его: `show` после правки должен завершиться с кодом 0.

**Ключ API** в `provider.env` меняйте только при пустом журнале и остановленном диспетчере. По ключу другого проекта поставщик отвечает о наших серверах «нет такого», смотритель считает их удалёнными и закрывает записи без предупреждения, а серверы остаются работать и стоят денег.

## Откат

Сначала серверы, потом смотритель: без него их некому удалить.

1. Остановите диспетчера, чтобы не было новых заказов, и посмотрите, что осталось:

   <!-- test: stop-daemon -->
   ```bash
   launchctl bootout gui/$UID/com.example.buildboxd
   python3 ~/server-rent/scripts/buildbox.py show
   ```

2. Для каждого сервера из журнала – пример:

   ```bash
   python3 ~/server-rent/scripts/buildbox.py delete ИМЯ
   ```

   Повторяйте `show` раз в несколько минут, пока он не напишет `no server in the ledger`. Сверьтесь с кабинетом поставщика.

3. Уберите смотрителя и оба файла:

   <!-- test: remove -->
   ```bash
   launchctl bootout gui/$UID/com.example.buildbox-reap
   rm ~/Library/LaunchAgents/com.example.buildbox-reap.plist ~/Library/LaunchAgents/com.example.buildboxd.plist
   ```

Настройка, ключи и журналы остаются в `~/.config/buildbox`, `~/.ssh/id_buildbox` и `~/.local/state/buildbox`. Удаляйте их сами и только после сверки с кабинетом: в журнале записано, какие серверы ваши. Ключ API отзовите в кабинете. Агентам после отката менять ничего не нужно: `remote-check.py` без диспетчера отвечает кодом 75, и проверка идёт на месте.

## Что ещё не проверено на настоящих

Проверено на подделках. На первом настоящем сервере и настоящем launchd посмотрите:

- **launchd.** `launchctl print` показывает путь к `buildbox.py` среди аргументов задания, как в шаге 6. Задания загружаются, смотритель запускается каждые 5 минут, диспетчер поднимается после сбоя и после перезагрузки со входом.
- **Настройка сервера для Python.** С площадки открываются github.com (uv и Python 3.13) и pypi.org. Журнал – `~/.local/state/buildbox/logs/setup-<имя>.log`, в нём строка `python tools …s`. Если она говорит «not installed», `python-full` будет отвечать 75.
- **Браузеры.** Кэш доезжает до сервера за 15 минут (около 300 МБ на Chromium), и Chromium там запускается: системные библиотеки ставит `box/setup.sh`.
- **`ratsia-full` целиком.** Ни разу не выполнялась на настоящем сервере: установка инструментов (`box/setup-ratsia.sh`, строка `ratsia tools …s` в журнале настройки), headless shell из кэша браузеров, проходы за Caddy 2.6.2, время и память (16 ядер, 12 ГБ и 15 минут в таблице `CHECKS` – оценка).
- **`python-full` целиком** под systemd: PostgreSQL поднимается от имени пользователя прогона, учёт pytest пишется, после прогона не остаётся процессов.
- **Память и время** `python-full`: 8 ГБ, 8 ядер и 15 минут в таблице `CHECKS` – оценка, а не замер. Сравните с `mem_peak_mb` и `minutes` в `runs.jsonl`.
- **Удаление.** После простоя сервера нет в кабинете.
