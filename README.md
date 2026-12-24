# Bot-Control

TUI-менеджер ботов на базе systemd + загрузочное меню для headless-сервера.

> **AI-generated project** — этот проект был полностью написан с помощью ИИ (opencode / big-pickle). Весь код, документация и структура сгенерированы нейросетью.

---

## Описание

Набор инструментов для управления процессами ботов (Telegram, Discord и т.д.) как systemd-сервисами на Linux-сервере без графического интерфейса.

- **`botctl.py`** — TUI-приложение на Python (curses) с dashboard-экраном с боковой панелью выбранной службы, оформленной карточкой свойств, цветовой индикацией и живым поиском для создания, запуска, остановки, настройки и мониторинга ботов
- **`start_choice.sh`** — загрузочное меню, показываемое при входе в TTY1 на сервере без дисплея

## Возможности

| Функция | Горячая клавиша | Описание |
|---|---|---|
| Список всех ботов | — | Таблица с именем, статусом, автозапуском и описанием |
| Запуск / Остановка | `F2` / `Enter` | Запуск или остановка сервиса |
| Перезапуск | `F3` / `P` | Явный перезапуск с проверкой результата |
| Автозапуск вкл/выкл | `F6` / `E` | `systemctl enable` / `disable` |
| Просмотр деталей | `F4` / `D` | PID, память, число перезапусков, путь unit и параметры состояния |
| Живой журнал | `F5` / `L` | Автообновление каждые 2 секунды, прокрутка и переход к последним записям |
| Алиасы службы | `F7` | Дополнительные имена для поиска; хранятся отдельно в `/etc/mybots/notes/aliases.json` |\n| Заметка / описание | `I` | Редактор заметок в Markdown (`/etc/mybots/notes/`) |
| Создать нового бота | `F9` / `N` | Пошаговый мастер с генерацией unit-файла и встроенным файловым диалогом |
| Adopt существующего | `F10` / `A` | Взять systemd-сервис, создать bot-unit; при ошибке запуска выполнить откат |
| Удалить бота | `F11` / `X` / `Del` | Резервная копия unit-файла, затем остановка и удаление |
| Поиск / фильтр | `F8` / `/` | Фильтр по имени, unit-файлу, описанию и состоянию; `F` сбрасывает |
| Поиск в списках | Ввод текста | Живая фильтрация в окнах выбора; Ctrl+U очищает строку поиска |
| Обновить список | `R` | Перечитать сервисы из systemd |
| Справка | `F1` / `?` | Открыть адаптивную подсказку по клавишам |
| Нижняя панель | `F1`–`F12` | Кнопки можно нажимать F-клавишами или мышью; клик выбирает службу, двойной клик запускает/останавливает её; колесо прокручивает список |\n| Выход | `F12` / `Q` | Завершить работу |\n| CLI-отчёт | `--report` | Цветной статус для SSH/скриптов |

### Файловый диалог при создании бота

В мастере создания (`N`) для скрипта, рабочей директории и исполняемого файла можно выбрать файловый диалог или ручной ввод пути.

- Стрелки вверх/вниз — перемещение по списку.
- `Enter` — открыть каталог или выбрать файл.
- `Backspace` — перейти в родительский каталог.
- `H` — показать/скрыть скрытые файлы.
- `/` — перейти к каталогу по введённому абсолютному пути.
- `S` — выбрать текущий каталог (при выборе рабочей директории).
- `Esc` — отменить выбор.

Диалог работает на стандартной библиотеке Python и не требует установки файлового менеджера.

## Требования

- Linux с **systemd**
- **Python 3** (только stdlib, без зависимостей)
- **root/sudo** (для управления сервисами)

## Установка

```bash
# Клонировать репозиторий
git clone https://github.com/Stexible/bot-control.git
cd bot-control

# (Опционально) Создать симлинк для удобства
sudo ln -s "$(pwd)/BOTS/botctl.py" /usr/local/bin/botctrl
```

## Использование

```bash
# TUI-менеджер (нужен root)
sudo python3 BOTS/botctl.py
# или через симлинк:
sudo botctrl

# CLI-отчёт (работает без root)
python3 BOTS/botctl.py --report
python3 BOTS/botctl.py --report --no-color

# Загрузочное меню (при входе на TTY1 без $DISPLAY)
./start_choice.sh
```

## Интерактивное управление при авторизации (TTY1)

Для серверов без постоянного использования GUI (например, Dell Server) настроено интерактивное меню выбора режима работы, которое запускается **строго в момент авторизации пользователя** в первой текстовой консоли. Это защищает ресурсы сервера: графическая оболочка (GDM3) не запустится автоматически, пока пользователь сам не выберет этот вариант после ввода логина и пароля.

### Как это реализовано

- **Скрипт выбора (`~/start_choice.sh`):** При запуске проверяет, находится ли пользователь на физическом мониторе в первой виртуальной консоли (`TTY1`) и не запущен ли дисплейный сервер. Если условия совпадают, выводится меню.
- **Механизм автозапуска:** Вызов скрипта интегрирован в конфигурационный файл bash-оболочки пользователя, благодаря чему он срабатывает автоматически сразу после успешного логина.

### Настройка для конкретного пользователя

Включать и выключать это меню можно индивидуально для любого пользователя в системе.

#### Включение меню

1. Перенесите `start_choice.sh` в доступное место (например, `/usr/local/bin/` или оставьте в домашней директории).
2. Откройте `.bashrc` нужного пользователя:
   ```bash
   nano ~/.bashrc
   ```
3. Прокрутите файл в самый конец и добавьте строку вызова скрипта:
   ```bash
   # Запуск интерактивного меню выбора режима (только для TTY1)
   ~/start_choice.sh
   ```
4. Сохраните файл (`Ctrl+O`, `Enter`) и выйдите (`Ctrl+X`).

#### Отключение меню

1. Откройте `.bashrc` этого пользователя:
   ```bash
   nano ~/.bashrc
   ```
2. Найдите в самом конце строку `~/start_choice.sh` и закомментируйте её (поставьте `#` в начале строки) или удалите:
   ```bash
   # ~/start_choice.sh
   ```
3. Сохраните изменения. При следующей авторизации меню беспокоить не будет.

### Поведение системы

- **Локальный вход через TTY1** (после ввода пароля): система выводит меню — запуск GUI, работа в консоли (с выводом статуса ботов), перезагрузка или выключение.
- **Удалённый доступ (SSH) / GUI-терминал:** скрипт распознаёт, что это не физический TTY1, и вместо меню просто выводит актуальный статус ботов (`botctl.py --report`).

## Структура

```
Bot-Control/
├── start_choice.sh       # Загрузочное меню (Bash)
├── README.md
└── BOTS/
    └── botctl.py         # TUI + CLI менеджер (Python 3)
```

## Как это работает

`botctl.py` управляет systemd-сервисами с префиксами `bot-`, `bot_` и `bot.` (например, `bot-telegram.service`, `bot_mailer.service`, `bot.backup.service`). Все сервисы группируются в `bots.target`. Заметки для каждого бота хранятся в `/etc/mybots/notes/<имя>.md`; заметки для `bot_` и `bot.` используют полное имя unit, чтобы не конфликтовать с `bot-`.

---

# Bot-Control

TUI service manager for bots based on systemd + boot menu for headless servers.

> **AI-generated project** — this project was fully written with the help of AI (opencode / big-pickle). All code, documentation, and structure were generated by a neural network.

---

## Description

A toolkit for managing bot processes (Telegram, Discord, etc.) as systemd services on a headless Linux server.

- **`botctl.py`** — a Python curses TUI with a dashboard layout with a selected-service side panel, framed property view, color status indicators, and live search for creating, starting, stopping, configuring, and monitoring bots
- **`start_choice.sh`** — a boot menu displayed at TTY1 login on displayless servers

## Features

| Feature | Hotkey | Description |
|---|---|---|
| List all bots | — | Table with name, status, auto-start, and description |
| Start / Stop | `F2` / `Enter` | Start or stop the service |
| Restart | `F3` / `P` | Explicit restart with state check |
| Toggle auto-start | `F6` / `E` | `systemctl enable` / `disable` |
| Service details | `F4` / `D` | PID, memory, restart count, unit path, and runtime state |
| Live journal | `F5` / `L` | Auto-refresh every 2 seconds, scroll, and jump to latest entries |
| Service aliases | `F7` | Extra searchable names, stored separately in `/etc/mybots/notes/aliases.json` |\n| Notes / description | `I` | Markdown notes editor (`/etc/mybots/notes/`) |
| Create new bot | `F9` / `N` | Step-by-step wizard with unit generation and built-in file picker |
| Adopt existing | `F10` / `A` | Create a bot unit from a systemd service; roll back if startup fails |
| Delete bot | `F11` / `X` / `Del` | Back up unit file, then stop and remove it |
| Search / filter | `F8` / `/` | Filter by name, unit file, description, and state; `F` clears it |
| Search in pickers | Type to filter | Live filtering in selection dialogs; Ctrl+U clears the query |
| Refresh list | `R` | Re-read services from systemd |
| Function bar | `F1`–`F12` | Buttons work with function keys or mouse; click selects a service, double-click toggles it, and the wheel scrolls the list |\n| Exit | `F12` / `Q` | Quit the manager |\n| Keyboard help | `F1` / `?` | Open the adaptive shortcut reference |
| CLI report | `--report` | Colored status for SSH / scripts |

### File picker in the bot creation wizard

In the create wizard (`N`), the script/entrypoint, working directory, and executable can be selected with the built-in file picker or entered manually.

- Up/Down — move through the list.
- `Enter` — open a directory or select a file.
- `Backspace` — go to the parent directory.
- `H` — show/hide hidden files.
- `/` — jump to a directory by entering its absolute path.
- `S` — select the current directory (when choosing a working directory).
- `Esc` — cancel.

The picker uses Python's standard library and does not require an external file manager.

## Requirements

- Linux with **systemd**
- **Python 3** (stdlib only, zero dependencies)
- **root/sudo** (for service management)

## Installation

```bash
git clone https://github.com/Stexible/bot-control.git
cd bot-control

# (Optional) Create a symlink for convenience
sudo ln -s "$(pwd)/BOTS/botctl.py" /usr/local/bin/botctrl
```

## Usage

```bash
# TUI manager (requires root)
sudo python3 BOTS/botctl.py
# or via symlink:
sudo botctrl

# CLI status report (works without root)
python3 BOTS/botctl.py --report
python3 BOTS/botctl.py --report --no-color

# Boot menu (on TTY1 with no $DISPLAY)
./start_choice.sh
```

## Interactive boot menu (TTY1)

For servers without constant GUI usage (e.g., Dell Server), an interactive mode-selection menu is configured to launch **strictly at user login** on the first text console. This protects server resources: the graphical shell (GDM3) will not start automatically until the user explicitly chooses that option after entering their username and password.

### How it works

- **Selection script (`~/start_choice.sh`):** On launch, it checks whether the user is on the physical monitor in the first virtual console (`TTY1`) and whether the display server is running. If conditions are met, the menu is displayed.
- **Auto-start mechanism:** The script call is integrated into the user's bash shell configuration file, so it triggers automatically right after a successful login.

### Setup for a specific user

You can enable or disable this menu individually for any user on the system.

#### Enabling the menu

1. Move `start_choice.sh` to an accessible location (e.g., `/usr/local/bin/` or keep it in the user's home directory).
2. Open `.bashrc` for the target user:
   ```bash
   nano ~/.bashrc
   ```
3. Scroll to the very end and add the script call:
   ```bash
   # Interactive boot menu (TTY1 only)
   ~/start_choice.sh
   ```
4. Save the file (`Ctrl+O`, `Enter`) and exit (`Ctrl+X`).

#### Disabling the menu

1. Open `.bashrc` for that user:
   ```bash
   nano ~/.bashrc
   ```
2. Find the `~/start_choice.sh` line at the end and comment it out (add `#` at the beginning) or remove it:
   ```bash
   # ~/start_choice.sh
   ```
3. Save changes. The menu will no longer appear on the next login.

### System behavior

- **Local login via TTY1** (after entering the password): the system displays the menu — launch GUI, work in console (with bot status overview), reboot, or shutdown.
- **Remote access (SSH) / GUI terminal:** the script detects that this is not a physical TTY1 and, instead of the menu, simply prints the current bot status (`botctl.py --report`).

## Structure

```
Bot-Control/
├── start_choice.sh       # Boot menu (Bash)
├── README.md
└── BOTS/
    └── botctl.py         # TUI + CLI manager (Python 3)
```

## How it works

`botctl.py` manages systemd services with the `bot-`, `bot_`, and `bot.` prefixes (e.g. `bot-telegram.service`, `bot_mailer.service`, `bot.backup.service`). All services are grouped under `bots.target`. Notes for legacy `bot-` units keep their existing `<name>.md` paths; `bot_` and `bot.` units use their full unit stem to avoid collisions. Service aliases are stored separately in `/etc/mybots/notes/aliases.json`, are searchable, and do not rename systemd units.

## License

MIT


### Алиасы служб / Service aliases

Алиасы — дополнительные поисковые имена конкретной службы, а не псевдонимы systemd и не отдельные службы. Например, для `bot-Mail.service` можно задать `почта, mail, mailer`; поиск по любому из этих слов найдёт исходную службу. В редакторе F7: Enter сохраняет список, пустая строка удаляет алиасы, Esc отменяет действие без изменений.

Aliases are alternate search terms for one service, not systemd aliases or additional services. For example, `почта, mail, mailer` can all find `bot-Mail.service`. In the F7 editor, Enter saves, an empty value removes aliases, and Esc cancels without changing anything.
