#!/usr/bin/env python3
"""
botctl — псевдографический (curses) менеджер systemd-сервисов для ваших ботов.

Управляемые сервисы имеют префикс "bot-", "bot_" или "bot." и входят
в bots.target — так они не путаются с системными и программными сервисами.

Запуск:
    sudo python3 botctl.py

Требует root (для systemctl start/stop/enable/disable системных юнитов
и для записи unit-файлов в /etc/systemd/system).
"""

import curses
import curses.textpad
import json
import locale
import tempfile
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime

PREFIX = "bot-"
BOT_PREFIXES = ("bot-", "bot_", "bot.")
TARGET_NAME = "bots.target"
UNIT_DIR = "/etc/systemd/system"
NOTES_DIR = "/etc/mybots/notes"
ALIASES_FILE = os.path.join(NOTES_DIR, "aliases.json")

# ---------------------------------------------------------------------------
# Низкоуровневые обёртки над systemctl / файловой системой
# ---------------------------------------------------------------------------

def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def systemctl(*args):
    return run(["systemctl"] + list(args))


def ensure_target():
    path = os.path.join(UNIT_DIR, TARGET_NAME)
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write("[Unit]\nDescription=All my custom bot services\n")
        systemctl("daemon-reload")


def ensure_notes_dir():
    os.makedirs(NOTES_DIR, exist_ok=True)


def is_bot_unit(unit):
    """Проверяет, относится ли имя unit к управляемым bot-сервисам."""
    return unit.endswith(".service") and unit.startswith(BOT_PREFIXES)


def list_bot_units():
    """Все bot-*, bot_* и bot.* сервисы, включая выключенные и failed."""
    result = systemctl("list-unit-files", "--type=service", "--no-legend")
    names = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if parts and is_bot_unit(parts[0]):
            names.append(parts[0])
    return sorted(set(names))


def list_all_service_units():
    """Все .service юниты в системе (для 'усыновления')."""
    result = systemctl("list-unit-files", "--type=service", "--no-legend")
    names = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].endswith(".service"):
            names.append(parts[0])
    return sorted(set(names))


def unit_show(name, prop):
    result = systemctl("show", name, "-p", prop, "--value")
    return result.stdout.strip()


def get_active_state(name):
    return unit_show(name, "ActiveState") or "unknown"


def get_enabled_state(name):
    result = systemctl("is-enabled", name)
    val = result.stdout.strip()
    return val if val else "unknown"

def is_enabled_state(state):
    return state in ("enabled", "enabled-runtime", "linked", "linked-runtime")


def get_description(name):
    return unit_show(name, "Description")


def short_name(unit):
    n = unit
    for prefix in BOT_PREFIXES:
        if n.startswith(prefix):
            n = n[len(prefix):]
            break
    if n.endswith(".service"):
        n = n[:-len(".service")]
    return n


def note_path(unit):
    # Старые bot- заметки остаются по прежнему имени; bot_ и bot.
    # получают отдельные файлы, чтобы одинаковые короткие имена не конфликтовали.
    stem = unit[:-len(".service")] if unit.endswith(".service") else unit
    if stem.startswith("bot-"):
        stem = stem[len("bot-"):]
    return os.path.join(NOTES_DIR, f"{stem}.md")


def read_note(unit):
    p = note_path(unit)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return f.read()
    return ""


def write_note(unit, text):
    ensure_notes_dir()
    with open(note_path(unit), "w", encoding="utf-8") as f:
        f.write(text)


def first_note_line(unit):
    for line in read_note(unit).splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line
    return get_description(unit) or ""


def parse_aliases(value):
    """Разбирает строку алиасов, убирает дубли и проверяет ввод."""
    aliases = []
    seen = set()
    for item in value.split(","):
        alias = item.strip()
        if not alias:
            continue
        if len(alias) > 40 or re.search(r"[\x00-\x1f\x7f,]", alias):
            raise ValueError(f"Некорректный алиас: {alias!r}")
        folded = alias.casefold()
        if folded not in seen:
            aliases.append(alias)
            seen.add(folded)
    return aliases


def load_alias_map():
    try:
        with open(ALIASES_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Файл aliases.json должен содержать JSON-объект.")
    return {
        str(unit): [str(alias) for alias in aliases if isinstance(alias, str)]
        for unit, aliases in data.items()
        if isinstance(aliases, list)
    }


def read_aliases(unit):
    return load_alias_map().get(unit, [])


def write_aliases(unit, aliases):
    """Атомарно сохраняет алиасы отдельно от systemd unit и заметок."""
    ensure_notes_dir()
    data = load_alias_map()
    if aliases:
        data[unit] = list(aliases)
    else:
        data.pop(unit, None)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=NOTES_DIR,
            prefix=".aliases-", suffix=".tmp", delete=False
        ) as f:
            temp_path = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(temp_path, ALIASES_FILE)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def collect_rows():
    rows = []
    for unit in list_bot_units():
        rows.append({
            "unit": unit,
            "name": short_name(unit),
            "active": get_active_state(unit),
            "enabled": get_enabled_state(unit),
            "desc": first_note_line(unit),
            "aliases": read_aliases(unit),
        })
    return rows


# ---------------------------------------------------------------------------
# curses-хелперы: цвета, модальные окна
# ---------------------------------------------------------------------------

COLOR_ACTIVE = 1
COLOR_INACTIVE = 2
COLOR_FAILED = 3
COLOR_ENABLED = 4
COLOR_HEADER = 5
COLOR_SELECTED = 6
COLOR_DIM = 7
COLOR_SHADOW = 8
COLOR_FKEY = 9


def init_colors():
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(COLOR_ACTIVE, curses.COLOR_GREEN, -1)
    curses.init_pair(COLOR_INACTIVE, curses.COLOR_YELLOW, -1)
    curses.init_pair(COLOR_FAILED, curses.COLOR_RED, -1)
    curses.init_pair(COLOR_ENABLED, curses.COLOR_CYAN, -1)
    curses.init_pair(COLOR_HEADER, curses.COLOR_BLACK, curses.COLOR_CYAN)
    curses.init_pair(COLOR_SELECTED, curses.COLOR_BLACK, curses.COLOR_WHITE)
    curses.init_pair(COLOR_DIM, curses.COLOR_WHITE, -1)
    curses.init_pair(COLOR_SHADOW, curses.COLOR_BLACK, curses.COLOR_BLACK)
    curses.init_pair(COLOR_FKEY, curses.COLOR_WHITE, curses.COLOR_BLUE)


def mouse_event(win):
    """Возвращает координаты мыши относительно окна и маску события."""
    try:
        _, mx, my, _, state = curses.getmouse()
        by, bx = win.getbegyx()
        return mx - bx, my - by, state
    except curses.error:
        return None


def mouse_wheel(state):
    up = state & (getattr(curses, "BUTTON4_PRESSED", 0) |
                  getattr(curses, "BUTTON4_CLICKED", 0))
    down = state & (getattr(curses, "BUTTON5_PRESSED", 0) |
                    getattr(curses, "BUTTON5_CLICKED", 0))
    return -1 if up else (1 if down else 0)


def mouse_button1(state):
    return bool(state & (
        getattr(curses, "BUTTON1_PRESSED", 0) |
        getattr(curses, "BUTTON1_CLICKED", 0) |
        getattr(curses, "BUTTON1_DOUBLE_CLICKED", 0)
    ))


def mouse_double_click(state):
    return bool(state & getattr(curses, "BUTTON1_DOUBLE_CLICKED", 0))


def centered_win(stdscr, height, width, title=""):
    max_y, max_x = stdscr.getmaxyx()
    height = min(height, max(3, max_y - 2))
    width = min(width, max(8, max_x - 2))
    y = max(0, (max_y - height) // 2)
    x = max(0, (max_x - width) // 2)
    # Затемняем фон, сохраняя исходные атрибуты символов.
    # В частности, A_ALTCHARSET нужен ACS-псевдографике (рамки/разделители):
    # обычный chgat(..., A_DIM) стирает этот атрибут и превращает линии в буквы.
    for row in range(max_y):
        for col in range(max_x):
            try:
                cell = stdscr.inch(row, col)
                attrs = cell & curses.A_ATTRIBUTES
                pair = curses.pair_number(cell)
                # Цветовая пара уже входит в A_ATTRIBUTES; chgat принимает
                # только координаты, длину и атрибуты, отдельного pair-аргумента нет.
                stdscr.chgat(row, col, 1, attrs | curses.A_DIM)
            except curses.error:
                pass
    stdscr.refresh()
    shadow_y = min(max(0, y + 1), max(0, max_y - 1))
    shadow_x = min(max(0, x + 2), max(0, max_x - 1))
    shadow_h = min(height, max_y - shadow_y)
    shadow_w = min(width, max_x - shadow_x)
    try:
        shadow = curses.newwin(shadow_h, shadow_w, shadow_y, shadow_x)
        for row in range(shadow_h):
            shadow.addstr(row, 0, " " * max(1, shadow_w - 1),
                          curses.color_pair(COLOR_SHADOW) | curses.A_DIM)
        shadow.refresh()
    except curses.error:
        pass
    win = curses.newwin(height, width, y, x)
    win.keypad(True)
    win.box()
    if title:
        win.addstr(0, 2, f" {title} ", curses.A_BOLD)
    return win


def message_box(stdscr, text, title="Сообщение"):
    lines = []
    for para in text.split("\n"):
        lines.extend(textwrap.wrap(para, 60) or [""])
    height = len(lines) + 4
    width = max(len(title) + 6, max((len(l) for l in lines), default=20) + 4, 30)
    win = centered_win(stdscr, height, width, title)
    for i, line in enumerate(lines):
        win.addstr(1 + i, 2, line)
    win.addstr(height - 2, 2, "Нажмите любую клавишу...", curses.A_DIM)
    win.refresh()
    win.getch()


SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def run_with_progress(stdscr, message, fn, *args, **kwargs):
    """Выполняет fn(*args, **kwargs) в фоновом потоке, показывая крутящийся
    спиннер и текст, чтобы было видно, что программа не зависла, а работает.
    Возвращает результат fn (или None, если fn упала с исключением — тогда
    исключение пробрасывается дальше после закрытия окна)."""
    box = {}

    def target():
        try:
            box["result"] = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — пробросим наверх после окна
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()

    height, width = 5, max(len(message) + 8, 36)
    win = centered_win(stdscr, height, width, "Выполняется")
    i = 0
    while thread.is_alive():
        frame = SPINNER_FRAMES[i % len(SPINNER_FRAMES)]
        win.move(2, 2)
        win.clrtoeol()
        try:
            win.addstr(2, 2, f"{frame} {message}")
        except curses.error:
            pass
        win.box()
        win.refresh()
        curses.napms(90)
        i += 1
    thread.join()

    if "error" in box:
        raise box["error"]
    return box.get("result")


def wait_for_active_state(stdscr, unit, message=None, timeout=5.0):
    """Ждём, пока юнит выйдет из переходного состояния 'activating'
    (например, из-за Type=notify), показывая спиннер, максимум timeout секунд.
    Возвращает финальное ActiveState."""
    if message is None:
        message = f"Проверяю запуск {unit}..."

    def poll():
        elapsed = 0.0
        step = 0.25
        state = get_active_state(unit)
        while state == "activating" and elapsed < timeout:
            time.sleep(step)
            elapsed += step
            state = get_active_state(unit)
        return state

    return run_with_progress(stdscr, message, poll)


def confirm(stdscr, text, title="Подтвердите"):
    lines = textwrap.wrap(text, 60)
    height = len(lines) + 4
    width = max(len(title) + 6, max((len(l) for l in lines), default=20) + 4, 30)
    win = centered_win(stdscr, height, width, title)
    for i, line in enumerate(lines):
        win.addstr(1 + i, 2, line)
    win.addstr(height - 2, 2, "[y] Да    [n/Esc] Нет", curses.A_BOLD)
    win.refresh()
    while True:
        ch = win.getch()
        if ch == curses.KEY_MOUSE:
            event = mouse_event(win)
            if event:
                mx, my, state = event
                if mouse_button1(state) and my == height - 2:
                    return mx < 13
            continue
        if ch in (ord("y"), ord("Y")):
            return True
        if ch in (ord("n"), ord("N"), 27):
            return False



def show_help(stdscr):
    """Адаптивная справка по клавишам с прокруткой на небольших терминалах."""
    entries = [
        ("НАВИГАЦИЯ", ""),
        ("↑ / ↓, j / k", "Перемещение по списку служб"),
        ("/", "Поиск по имени, unit, описанию и состоянию"),
        ("F", "Сбросить фильтр"),
        ("R", "Обновить список и состояния"),
        ("Enter / Space", "Запустить или остановить службу"),
        ("P", "Перезапустить службу"),
        ("D", "Подробные свойства systemd"),
        ("L / F5", "Живой журнал службы (journalctl)"),
        ("F1–F12", "Действия через нижнюю панель"),
        ("Мышь", "Выбор службы и нажатие кнопок нижней панели"),
        ("E", "Включить или отключить автозапуск"),
        ("F7", "Редактировать алиасы службы"),
        ("I", "Изменить заметку / описание"),
        ("X / Delete", "Удалить управляемую службу"),
        ("N", "Создать новую службу"),
        ("A", "Усыновить существующий unit"),
        ("Q", "Выход"),
        ("", ""),
        ("ПОДСКАЗКИ", ""),
        ("bot-, bot_, bot.", "Все три префикса распознаются автоматически"),
        ("Без root", "Доступен просмотр; изменения заблокированы"),
        ("", ""),
        ("Esc / Q", "Закрыть эту справку"),
    ]
    max_y, max_x = stdscr.getmaxyx()
    if max_y < 8 or max_x < 36:
        message_box(stdscr, "Увеличьте окно терминала, чтобы открыть справку.", "Справка")
        return
    height = min(max_y - 2, len(entries) + 4)
    width = min(max_x - 4, 84)
    win = centered_win(stdscr, height, width, "СПРАВКА · КЛАВИШИ")
    top = 0
    visible = height - 4
    while True:
        win.erase()
        win.box()
        win.addstr(0, 2, " СПРАВКА · КЛАВИШИ ", curses.A_BOLD)
        for row in range(visible):
            i = top + row
            if i >= len(entries):
                break
            key, description = entries[i]
            y = 1 + row
            if not key:
                continue
            if not description:
                win.addstr(y, 2, key, curses.color_pair(COLOR_HEADER) | curses.A_BOLD)
            else:
                key_width = min(20, max(12, width // 3))
                win.addstr(y, 2, key[:key_width].ljust(key_width), curses.color_pair(COLOR_ENABLED) | curses.A_BOLD)
                win.addstr(y, 3 + key_width, description[:width - key_width - 6])
        footer = "↑/↓ прокрутка   PgUp/PgDn страница   Q/Esc закрыть"
        win.addstr(height - 2, 2, footer[:width - 4], curses.A_DIM)
        win.refresh()
        ch = win.getch()
        if ch in (ord("q"), ord("Q"), 27, curses.KEY_F1):
            return
        if ch == curses.KEY_UP:
            top = max(0, top - 1)
        elif ch == curses.KEY_DOWN:
            top = min(max(0, len(entries) - visible), top + 1)
        elif ch == curses.KEY_NPAGE:
            top = min(max(0, len(entries) - visible), top + visible)
        elif ch == curses.KEY_PPAGE:
            top = max(0, top - visible)

def _read_text_field(win, y, x, maxlen, initial=""):
    """Однострочный ввод с поддержкой Backspace/Delete/стрелок и Unicode (кириллица).

    Используем get_wch() вместо getstr()/getch() — только он корректно
    декодирует многобайтовые UTF-8 последовательности (иначе кириллица
    приходит побайтово и превращается в мусор).
    """
    chars = list(initial)
    pos = len(chars)
    curses.curs_set(1)
    while True:
        win.move(y, x)
        win.clrtoeol()
        display = "".join(chars)
        if len(display) > maxlen:
            display = display[-maxlen:]
        try:
            win.addstr(y, x, display)
        except curses.error:
            pass
        win.move(y, x + min(pos, maxlen))
        win.refresh()
        try:
            ch = win.get_wch()
        except curses.error:
            continue

        if isinstance(ch, str):
            code = ord(ch) if len(ch) == 1 else -1
            if code in (10, 13):  # Enter
                break
            elif code == 27:  # Esc
                curses.curs_set(0)
                return None
            elif code in (8, 127):  # Backspace (разные терминалы шлют по-разному)
                if pos > 0:
                    chars.pop(pos - 1)
                    pos -= 1
            elif code >= 32 or code == 0:
                if len(chars) < 500:
                    chars.insert(pos, ch)
                    pos += 1
        else:
            if ch == curses.KEY_LEFT:
                pos = max(0, pos - 1)
            elif ch == curses.KEY_RIGHT:
                pos = min(len(chars), pos + 1)
            elif ch == curses.KEY_BACKSPACE:
                if pos > 0:
                    chars.pop(pos - 1)
                    pos -= 1
            elif ch == curses.KEY_DC:  # Delete — стереть символ справа от курсора
                if pos < len(chars):
                    chars.pop(pos)
            elif ch == curses.KEY_HOME:
                pos = 0
            elif ch == curses.KEY_END:
                pos = len(chars)
    curses.curs_set(0)
    return "".join(chars)


def prompt_line(stdscr, title, initial=""):
    height, width = 5, 60
    win = centered_win(stdscr, height, width, title)
    win.addstr(2, 2, "> ")
    win.refresh()
    result = _read_text_field(win, 2, 4, width - 6, initial)
    return (result if result is not None else initial).strip()


def edit_multiline(stdscr, title, initial_text=""):
    """Многострочный редактор описания.

    Собственная реализация (без curses.textpad.Textbox), потому что
    стандартный Textbox не поддерживает клавишу Delete и ломает
    кириллицу/UTF-8 при вводе. Ctrl-G — сохранить, Esc — отменить.
    """
    max_y, max_x = stdscr.getmaxyx()
    height, width = max_y - 4, max_x - 8
    win = centered_win(stdscr, height, width, f"{title}  (Ctrl-G сохранить, Esc отмена)")
    inner_h = height - 2
    inner_w = width - 2

    lines = initial_text.splitlines() or [""]
    cy, cx = 0, 0
    top = 0
    curses.curs_set(1)

    while True:
        if cy < top:
            top = cy
        elif cy >= top + inner_h:
            top = cy - inner_h + 1

        for row in range(inner_h):
            win.move(1 + row, 1)
            win.clrtoeol()
            i = top + row
            if i < len(lines):
                try:
                    win.addstr(1 + row, 1, lines[i][:inner_w])
                except curses.error:
                    pass
        win.box()
        win.addstr(0, 2, f" {title} ", curses.A_BOLD)
        screen_y = 1 + (cy - top)
        screen_x = 1 + min(cx, inner_w - 1)
        try:
            win.move(screen_y, screen_x)
        except curses.error:
            pass
        win.refresh()

        try:
            ch = win.get_wch()
        except curses.error:
            continue

        if isinstance(ch, str):
            code = ord(ch) if len(ch) == 1 else -1
            if code == 7:  # Ctrl-G — сохранить
                curses.curs_set(0)
                return "\n".join(lines)
            elif code == 27:  # Esc — отмена
                curses.curs_set(0)
                return None
            elif code in (10, 13):  # Enter — разбить строку
                line = lines[cy]
                lines[cy] = line[:cx]
                lines.insert(cy + 1, line[cx:])
                cy += 1
                cx = 0
            elif code in (8, 127):  # Backspace
                if cx > 0:
                    line = lines[cy]
                    lines[cy] = line[: cx - 1] + line[cx:]
                    cx -= 1
                elif cy > 0:
                    prev_len = len(lines[cy - 1])
                    lines[cy - 1] += lines[cy]
                    del lines[cy]
                    cy -= 1
                    cx = prev_len
            elif code >= 32 or code == 0:
                line = lines[cy]
                lines[cy] = line[:cx] + ch + line[cx:]
                cx += 1
        else:
            if ch == curses.KEY_LEFT:
                if cx > 0:
                    cx -= 1
                elif cy > 0:
                    cy -= 1
                    cx = len(lines[cy])
            elif ch == curses.KEY_RIGHT:
                if cx < len(lines[cy]):
                    cx += 1
                elif cy < len(lines) - 1:
                    cy += 1
                    cx = 0
            elif ch == curses.KEY_UP:
                if cy > 0:
                    cy -= 1
                    cx = min(cx, len(lines[cy]))
            elif ch == curses.KEY_DOWN:
                if cy < len(lines) - 1:
                    cy += 1
                    cx = min(cx, len(lines[cy]))
            elif ch == curses.KEY_HOME:
                cx = 0
            elif ch == curses.KEY_END:
                cx = len(lines[cy])
            elif ch == curses.KEY_BACKSPACE:
                if cx > 0:
                    line = lines[cy]
                    lines[cy] = line[: cx - 1] + line[cx:]
                    cx -= 1
                elif cy > 0:
                    prev_len = len(lines[cy - 1])
                    lines[cy - 1] += lines[cy]
                    del lines[cy]
                    cy -= 1
                    cx = prev_len
            elif ch == curses.KEY_DC:  # Delete — стереть символ СПРАВА от курсора
                line = lines[cy]
                if cx < len(line):
                    lines[cy] = line[:cx] + line[cx + 1:]
                elif cy < len(lines) - 1:
                    lines[cy] += lines[cy + 1]
                    del lines[cy + 1]
            elif ch == curses.KEY_NPAGE:
                cy = min(len(lines) - 1, cy + inner_h)
                cx = min(cx, len(lines[cy]))
            elif ch == curses.KEY_PPAGE:
                cy = max(0, cy - inner_h)
                cx = min(cx, len(lines[cy]))


def filter_list_items(items, query):
    """Фильтрация списка по подстроке без учёта регистра."""
    needle = query.casefold().strip()
    if not needle:
        return list(enumerate(items))
    return [(i, item) for i, item in enumerate(items) if needle in item.casefold()]


def select_from_list(stdscr, title, items):
    """Интерактивный список с живым поиском. Возвращает исходный индекс или None."""
    if not items:
        message_box(stdscr, "Список пуст.", title)
        return None

    max_y, max_x = stdscr.getmaxyx()
    height = max(8, min(max_y - 2, 24))
    width = max(24, min(max_x - 2, 100))
    win = centered_win(stdscr, height, width, title)
    query = ""
    idx = 0
    top = 0
    visible = max(1, height - 6)
    curses.curs_set(0)

    while True:
        filtered = filter_list_items(items, query)
        if filtered:
            idx = min(idx, len(filtered) - 1)
        else:
            idx = 0
        if idx < top:
            top = idx
        elif idx >= top + visible:
            top = idx - visible + 1
        top = max(0, min(top, max(0, len(filtered) - visible)))

        win.erase()
        win.box()
        win.addstr(0, 2, f" {title} ", curses.A_BOLD)
        win.addstr(1, 2, "Поиск:", curses.A_BOLD)
        search_text = query or "введите часть имени сервиса..."
        search_attr = curses.A_NORMAL if query else curses.A_DIM
        win.addstr(1, 10, search_text[:width - 13], search_attr)
        win.hline(2, 1, curses.ACS_HLINE, width - 2)
        for row in range(visible):
            screen_y = 3 + row
            win.move(screen_y, 1)
            win.clrtoeol()
            if top + row < len(filtered):
                original_index, item = filtered[top + row]
                marker = "› " if top + row == idx else "  "
                line = marker + item
                attr = curses.color_pair(COLOR_SELECTED) | curses.A_BOLD if top + row == idx else curses.A_NORMAL
                win.addstr(screen_y, 2, line[:width - 4], attr)
        if not filtered:
            win.addstr(3, 3, "Совпадений нет — измените фильтр.", curses.color_pair(COLOR_INACTIVE))
        count = f"{len(filtered)} из {len(items)}"
        win.addstr(height - 2, 2, f"{count}   ↑/↓ выбор  Enter подтвердить  Esc назад", curses.A_DIM)
        win.refresh()

        try:
            ch = win.get_wch()
        except curses.error:
            continue

        if ch == curses.KEY_MOUSE:
            event = mouse_event(win)
            if not event:
                continue
            mx, my, state = event
            wheel = mouse_wheel(state)
            if wheel:
                idx = max(0, min(max(0, len(filtered) - 1), idx + wheel))
                continue
            if mouse_button1(state) and 3 <= my < 3 + visible and 1 <= mx < width - 1:
                clicked_idx = top + my - 3
                if clicked_idx < len(filtered):
                    idx = clicked_idx
                    if mouse_double_click(state):
                        return filtered[idx][0]
            continue

        if isinstance(ch, str):
            code = ord(ch) if len(ch) == 1 else -1
            if code in (10, 13):
                return filtered[idx][0] if filtered else None
            if code == 27:
                return None
            if code in (8, 127):
                if query:
                    query = query[:-1]
                    idx = top = 0
            elif code == 21:  # Ctrl-U — очистить фильтр
                query = ""
                idx = top = 0
            elif code >= 32:
                query += ch
                idx = top = 0
        else:
            if ch == curses.KEY_UP:
                idx = max(0, idx - 1)
            elif ch == curses.KEY_DOWN:
                idx = min(max(0, len(filtered) - 1), idx + 1)
            elif ch == curses.KEY_NPAGE:
                idx = min(max(0, len(filtered) - 1), idx + visible)
            elif ch == curses.KEY_PPAGE:
                idx = max(0, idx - visible)
            elif ch == curses.KEY_HOME:
                idx = 0
            elif ch == curses.KEY_END:
                idx = max(0, len(filtered) - 1)
            elif ch == curses.KEY_BACKSPACE and query:
                query = query[:-1]
                idx = top = 0



def list_directory_entries(path, show_hidden=False, directories_only=False):
    """Возвращает отсортированные (каталоги, файлы); скрытые элементы опциональны."""
    directories, files = [], []
    with os.scandir(path) as entries:
        for entry in entries:
            if not show_hidden and entry.name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=True):
                    directories.append(entry.name)
                elif not directories_only and entry.is_file(follow_symlinks=True):
                    files.append(entry.name)
            except OSError:
                continue
    return sorted(directories, key=str.casefold), sorted(files, key=str.casefold)


def browse_path(stdscr, title, start_path="/", select_directory=False):
    """Псевдооконный файловый диалог. Enter открывает, Backspace — вверх,
    H показывает скрытые файлы, / вводит путь, S выбирает текущий каталог."""
    current = os.path.abspath(os.path.expanduser(start_path or "/"))
    if not os.path.isdir(current):
        current = os.path.dirname(current) or "/"
    show_hidden = False
    selected = 0
    top = 0
    max_y, max_x = stdscr.getmaxyx()
    height = max(10, min(max_y - 4, 24))
    width = max(40, min(max_x - 4, 100))
    win = centered_win(stdscr, height, width, title)

    while True:
        try:
            directories, files = list_directory_entries(
                current, show_hidden, directories_only=select_directory
            )
            error = ""
        except OSError as exc:
            directories, files, error = [], [], str(exc)

        entries = [("dir", "..", "..")]
        entries.extend(("dir", name, name + "/") for name in directories)
        if not select_directory:
            entries.extend(("file", name, name) for name in files)
        selected = min(selected, max(0, len(entries) - 1))
        visible = height - 5
        if selected < top:
            top = selected
        elif selected >= top + visible:
            top = selected - visible + 1

        win.erase()
        win.box()
        win.addstr(0, 2, f" {title} ", curses.A_BOLD)
        path_label = current
        if len(path_label) > width - 4:
            path_label = "…" + path_label[-(width - 5):]
        win.addstr(1, 2, path_label[:width - 4], curses.A_UNDERLINE)
        if error:
            win.addstr(2, 2, error[:width - 4], curses.color_pair(COLOR_FAILED))
        for row in range(visible):
            index = top + row
            y = 2 + row
            win.move(y, 1)
            win.clrtoeol()
            if index < len(entries):
                kind, name, label = entries[index]
                prefix = "[D] " if kind == "dir" else "    "
                text = (prefix + label)[:width - 5]
                attr = curses.color_pair(COLOR_SELECTED) if index == selected else (
                    curses.color_pair(COLOR_ENABLED) if kind == "dir" else curses.A_NORMAL
                )
                win.addstr(y, 2, text, attr)
        footer = "Enter открыть/выбрать  Backspace вверх  H скрытые  / путь  S этот каталог  Esc отмена"
        win.addstr(height - 2, 2, footer[:width - 4], curses.A_DIM)
        win.refresh()

        ch = win.getch()
        if ch == curses.KEY_MOUSE:
            event = mouse_event(win)
            if not event:
                continue
            mx, my, state = event
            wheel = mouse_wheel(state)
            if wheel:
                selected = max(0, min(len(entries) - 1, selected + wheel))
                continue
            if mouse_button1(state) and 2 <= my < 2 + visible and 1 <= mx < width - 1:
                clicked = top + my - 2
                if clicked < len(entries):
                    selected = clicked
                    if mouse_double_click(state):
                        ch = curses.KEY_ENTER
                    else:
                        continue
                else:
                    continue
            else:
                continue
        if ch in (27, ord("q"), ord("Q")):
            return None
        if ch in (curses.KEY_UP, ord("k")):
            selected = max(0, selected - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            selected = min(len(entries) - 1, selected + 1)
        elif ch == curses.KEY_NPAGE:
            selected = min(len(entries) - 1, selected + visible)
        elif ch == curses.KEY_PPAGE:
            selected = max(0, selected - visible)
        elif ch in (curses.KEY_BACKSPACE, 8, 127):
            parent = os.path.dirname(current.rstrip(os.sep)) or os.sep
            current, selected, top = parent, 0, 0
        elif ch in (ord("h"), ord("H")):
            show_hidden = not show_hidden
            selected = top = 0
        elif ch == ord("/"):
            typed = prompt_line(stdscr, "Перейти к абсолютному пути", current)
            candidate = os.path.abspath(os.path.expanduser(typed))
            if os.path.isdir(candidate):
                current, selected, top = candidate, 0, 0
            else:
                message_box(stdscr, "Такого каталога нет.", "Путь не найден")
        elif ch in (ord("s"), ord("S")) and select_directory:
            return current
        elif ch in (10, 13, curses.KEY_ENTER) and entries:
            kind, name, _ = entries[selected]
            candidate = os.path.abspath(os.path.join(current, name))
            if kind == "dir":
                current, selected, top = candidate, 0, 0
            elif not select_directory and os.path.isfile(candidate):
                return candidate


def choose_path(stdscr, title, initial, start_path, select_directory=False):
    """Даёт выбрать путь через файловый диалог или ввести его вручную."""
    choices = ["Открыть файловый диалог", "Ввести путь вручную"]
    choice = select_from_list(stdscr, title, choices)
    if choice is None:
        return initial
    if choice == 0:
        selected = browse_path(stdscr, title, start_path, select_directory)
        return selected if selected is not None else initial
    return prompt_line(stdscr, title, initial)

def show_logs(stdscr, unit):
    """Живой просмотр journalctl с автообновлением и ручной прокруткой."""
    limit = 500
    top = 0
    follow = True
    last_refresh = 0.0

    def refresh_logs():
        result = subprocess.run(
            ["journalctl", "-u", unit, "-n", str(limit), "--no-pager", "-o", "short-iso"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode != 0:
            return [f"Ошибка journalctl: {result.stderr.strip() or result.returncode}"]
        return result.stdout.splitlines() or ["(нет записей в журнале)"]

    try:
        lines = refresh_logs()
    except (OSError, subprocess.TimeoutExpired) as exc:
        lines = [f"Не удалось прочитать журнал: {exc}"]

    stdscr.timeout(500)
    try:
        while True:
            max_y, max_x = stdscr.getmaxyx()
            visible = max(1, max_y - 3)
            if follow:
                top = max(0, len(lines) - visible)
            top = max(0, min(top, max(0, len(lines) - visible)))
            stdscr.erase()
            stdscr.addstr(0, 1, f" ЖУРНАЛ · {unit} "[:max_x - 2], curses.A_BOLD)
            for row in range(visible):
                index = top + row
                if index >= len(lines):
                    break
                try:
                    stdscr.addstr(1 + row, 0, lines[index][:max_x - 1])
                except curses.error:
                    pass
            status = "LIVE" if follow else "ПАУЗА"
            footer = f" {status} · ↑/↓ прокрутка · PgUp/PgDn · G вниз · R обновить · Q назад "
            stdscr.addstr(max_y - 1, 0, footer[:max_x - 1].ljust(max_x - 1),
                          curses.color_pair(COLOR_HEADER) | curses.A_BOLD)
            stdscr.refresh()
            now = time.monotonic()
            if now - last_refresh >= 2.0:
                was_at_bottom = top >= max(0, len(lines) - visible)
                try:
                    lines = refresh_logs()
                    if was_at_bottom:
                        follow = True
                except (OSError, subprocess.TimeoutExpired) as exc:
                    lines = [f"Ошибка обновления: {exc}"]
                last_refresh = now
            ch = stdscr.getch()
            if ch == -1:
                continue
            if ch == curses.KEY_MOUSE:
                event = mouse_event(stdscr)
                if event:
                    _, _, state = event
                    wheel = mouse_wheel(state)
                    if wheel:
                        follow = False
                        top = max(0, min(max(0, len(lines) - visible), top + wheel))
                continue
            if ch in (ord("q"), ord("Q"), 27):
                return
            elif ch == curses.KEY_UP:
                follow = False
                top = max(0, top - 1)
            elif ch == curses.KEY_DOWN:
                top = min(max(0, len(lines) - visible), top + 1)
                follow = top >= max(0, len(lines) - visible)
            elif ch == curses.KEY_NPAGE:
                top = min(max(0, len(lines) - visible), top + visible)
                follow = top >= max(0, len(lines) - visible)
            elif ch == curses.KEY_PPAGE:
                follow = False
                top = max(0, top - visible)
            elif ch in (ord("g"), ord("G")):
                follow = True
                top = max(0, len(lines) - visible)
            elif ch in (ord("r"), ord("R")):
                try:
                    lines = refresh_logs()
                    last_refresh = time.monotonic()
                except (OSError, subprocess.TimeoutExpired) as exc:
                    lines = [f"Ошибка обновления: {exc}"]
    finally:
        stdscr.timeout(-1)
        stdscr.erase()
        stdscr.refresh()


# ---------------------------------------------------------------------------
# Действия
# ---------------------------------------------------------------------------

def recent_log_lines(unit, count=8):
    """Последние строки журнала сервиса для карточки свойств."""
    try:
        result = subprocess.run(
            ["journalctl", "-u", unit, "-n", str(count), "--no-pager", "-o", "short-iso"],
            capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"Журнал недоступен: {exc}"]
    if result.returncode != 0:
        return [f"Журнал недоступен: {result.stderr.strip() or result.returncode}"]
    return result.stdout.splitlines()[-count:] or ["(записей пока нет)"]


def show_details(stdscr, unit):
    """Карточка свойств systemd-unit и последние строки журнала с прокруткой."""
    properties = (
        "Description", "ActiveState", "SubState", "UnitFileState",
        "FragmentPath", "User", "Group", "WorkingDirectory",
        "MainPID", "NRestarts", "MemoryCurrent", "ActiveEnterTimestamp",
        "Result", "ExecMainCode", "ExecMainStatus",
    )
    args = ["show", unit, "--no-pager"]
    for prop in properties:
        args.extend(["-p", prop])
    result = systemctl(*args)
    values = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value.strip()

    labels = (
        ("Description", "Описание"),
        ("ActiveState", "Состояние"),
        ("SubState", "Подсостояние"),
        ("UnitFileState", "Автозапуск"),
        ("FragmentPath", "Файл unit"),
        ("User", "Пользователь"),
        ("Group", "Группа"),
        ("WorkingDirectory", "Рабочая папка"),
        ("MainPID", "PID"),
        ("NRestarts", "Перезапуски"),
        ("MemoryCurrent", "Память"),
        ("ActiveEnterTimestamp", "Последний запуск"),
        ("Result", "Результат"),
        ("ExecMainCode", "Код завершения"),
        ("ExecMainStatus", "Статус завершения"),
    )

    entries = []
    if result.returncode != 0:
        entries.append(("Ошибка systemd", result.stderr.strip() or "Не удалось получить свойства"))
    else:
        for key, label in labels:
            value = values.get(key, "") or "—"
            if key == "MemoryCurrent" and value.isdigit():
                value = f"{int(value) / (1024 * 1024):.1f} MiB"
            entries.append((label, value))

    entries.append(("ПОСЛЕДНИЕ ЗАПИСИ ЖУРНАЛА", ""))
    entries.extend(("", line) for line in recent_log_lines(unit, 8))

    max_y, max_x = stdscr.getmaxyx()
    height = max(8, max_y - 4)
    width = max(40, max_x - 8)
    win = centered_win(stdscr, height, width, f" СВОЙСТВА СЛУЖБЫ · {unit} ")
    top = 0
    visible = height - 5
    while True:
        win.erase()
        win.box()
        win.addstr(0, 2, f" СВОЙСТВА · {unit} ", curses.A_BOLD)
        win.hline(2, 1, curses.ACS_HLINE, width - 2)
        for row in range(visible):
            i = top + row
            y = 3 + row
            if i >= len(entries):
                break
            label, value = entries[i]
            label_w = min(22, max(14, width // 4))
            if label == "ПОСЛЕДНИЕ ЗАПИСИ ЖУРНАЛА":
                win.addstr(y, 2, label[:width - 4], curses.color_pair(COLOR_ENABLED) | curses.A_BOLD)
                continue
            if not label:
                win.addstr(y, 2, str(value)[:width - 4], curses.A_NORMAL)
                continue
            win.addstr(y, 2, label[:label_w].ljust(label_w), curses.A_DIM)
            color = curses.A_BOLD
            if label == "Состояние":
                state = value.casefold()
                color = curses.color_pair(
                    COLOR_ACTIVE if state == "active" else
                    COLOR_FAILED if state == "failed" else COLOR_INACTIVE
                ) | curses.A_BOLD
            win.addstr(y, 3 + label_w, str(value)[:width - label_w - 6], color)
        win.hline(height - 3, 1, curses.ACS_HLINE, width - 2)
        footer = f"{top + 1 if entries else 0}–{min(top + visible, len(entries))} / {len(entries)}   ↑/↓ прокрутка   PgUp/PgDn страница   Q/Esc назад"
        win.addstr(height - 2, 2, footer[:width - 4], curses.A_DIM)
        win.refresh()
        ch = win.getch()
        if ch == curses.KEY_MOUSE:
            event = mouse_event(win)
            if event:
                _, _, state = event
                wheel = mouse_wheel(state)
                if wheel:
                    top = max(0, min(max(0, len(entries) - visible), top + wheel))
            continue
        if ch in (ord("q"), ord("Q"), 27):
            return
        elif ch == curses.KEY_UP:
            top = max(0, top - 1)
        elif ch == curses.KEY_DOWN:
            top = min(max(0, len(entries) - visible), top + 1)
        elif ch == curses.KEY_NPAGE:
            top = min(max(0, len(entries) - visible), top + visible)
        elif ch == curses.KEY_PPAGE:
            top = max(0, top - visible)


def action_toggle_active(stdscr, unit):
    state = get_active_state(unit)
    verb = "stop" if state == "active" else "start"
    verb_ru = "Останавливаю" if verb == "stop" else "Запускаю"
    result = run_with_progress(stdscr, f"{verb_ru} {unit}...", systemctl, verb, unit)
    if result.returncode != 0:
        message_box(stdscr, f"Ошибка:\n{result.stderr.strip()}", "Не удалось выполнить")
    elif verb == "start":
        # даём сервису шанс выйти из переходного состояния, чтобы таблица
        # сразу показала честный статус, а не мимолётный "activating"
        wait_for_active_state(stdscr, unit, f"Проверяю запуск {unit}...", timeout=3.0)


def action_restart(stdscr, unit):
    result = run_with_progress(stdscr, f"Перезапускаю {unit}...", systemctl, "restart", unit)
    if result.returncode != 0:
        message_box(stdscr, f"Ошибка перезапуска:\n{result.stderr.strip()}", "Не удалось выполнить")
        return
    state = wait_for_active_state(stdscr, unit, f"Проверяю {unit}...", timeout=5.0)
    if state != "active":
        message_box(stdscr, f"{unit} после перезапуска не стал active (state={state}). Посмотрите журнал клавишей L.", "Проблема запуска")


def action_toggle_enabled(stdscr, unit):
    state = get_enabled_state(unit)
    verb = "disable" if is_enabled_state(state) else "enable"
    verb_ru = "Отключаю автозапуск" if verb == "disable" else "Включаю автозапуск"
    result = run_with_progress(stdscr, f"{verb_ru} {unit}...", systemctl, verb, unit)
    if result.returncode != 0:
        message_box(stdscr, f"Ошибка:\n{result.stderr.strip()}", "Не удалось выполнить")


def action_remove(stdscr, unit):
    if not is_bot_unit(unit):
        message_box(stdscr, f"Отказ: {unit} не является bot-сервисом.", "Защита")
        return
    if not confirm(stdscr,
                   f"Удалить сервис {unit} полностью?\n"
                   "Unit-файл будет сохранён в резервную копию. Состояние сервиса при ошибке будет восстановлено.",
                   "Удаление сервиса"):
        return

    def do_remove():
        path = os.path.join(UNIT_DIR, unit)
        if not os.path.isfile(path):
            raise RuntimeError(f"Unit-файл не найден: {path}")

        backup_dir = os.path.join(NOTES_DIR, "unit-backups")
        os.makedirs(backup_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = os.path.join(backup_dir, f"{unit}.{stamp}.bak")
        shutil.copy2(path, backup_path)
        was_enabled = is_enabled_state(get_enabled_state(unit))
        was_active = get_active_state(unit) == "active"

        try:
            result = systemctl("stop", unit)
            if result.returncode != 0:
                raise RuntimeError(f"Не удалось остановить {unit}: {result.stderr.strip()}")

            if was_enabled:
                result = systemctl("disable", unit)
                if result.returncode != 0:
                    raise RuntimeError(f"Не удалось отключить автозапуск {unit}: {result.stderr.strip()}")

            os.remove(path)
            result = systemctl("daemon-reload")
            if result.returncode != 0:
                raise RuntimeError(f"daemon-reload: {result.stderr.strip()}")
        except Exception:
            if not os.path.exists(path):
                shutil.copy2(backup_path, path)
            systemctl("daemon-reload")
            if was_enabled:
                systemctl("enable", unit)
            if was_active:
                systemctl("start", unit)
            raise
        return backup_path

    try:
        backup_path = run_with_progress(stdscr, f"Удаляю {unit}...", do_remove)
    except Exception as exc:
        message_box(stdscr, f"{exc}\n\nВыполнена попытка вернуть исходный unit и его состояние.", "Удаление не завершено")
        return
    message_box(stdscr, f"{unit} удалён.\nРезервная копия: {backup_path}", "Готово")


def action_edit_aliases(stdscr, unit):
    current = read_aliases(unit)
    height, width = 8, 76
    win = centered_win(stdscr, height, width, "Алиасы службы")
    win.addstr(1, 2, "Алиасы — дополнительные имена, по которым можно найти эту службу.")
    win.addstr(2, 2, "Они участвуют в поиске, но не переименовывают systemd-unit")
    win.addstr(3, 2, "и не создают новые службы. Несколько имён разделяйте запятыми:")
    win.addstr(4, 2, "например: почта, mail, mailer")
    win.addstr(6, 2, "Enter — сохранить · пустая строка — удалить · Esc — отмена", curses.A_DIM)
    win.refresh()
    raw = _read_text_field(win, 5, 4, width - 6, ", ".join(current))
    if raw is None:
        return
    raw = raw.strip()
    try:
        aliases = parse_aliases(raw)
        alias_keys = {alias.casefold() for alias in aliases}
        alias_map = load_alias_map()
        conflicts = [
            (other_unit, alias)
            for other_unit, values in alias_map.items()
            if other_unit != unit
            for alias in values
            if alias.casefold() in alias_keys
        ]
        if conflicts:
            details = "\n".join(f"{alias} — {other_unit}" for other_unit, alias in conflicts)
            raise ValueError("Эти алиасы уже назначены другим службам:\\n" + details)
        write_aliases(unit, aliases)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        message_box(stdscr, str(exc), "Не удалось сохранить алиасы")
        return
    message_box(
        stdscr,
        "Алиасы сохранены." if aliases else "Все алиасы этой службы удалены.",
        "Готово",
    )


def action_edit_description(stdscr, unit):
    current = read_note(unit)
    if not current:
        current = f"# {short_name(unit)}\n\nОписание: \nРепозиторий/путь: \nСоздан: {datetime.now():%Y-%m-%d}\n"
    new_text = edit_multiline(stdscr, f"Описание: {unit}", current)
    if new_text is not None:
        write_note(unit, new_text)


def systemd_quote_arg(value):
    """Экранирует один аргумент systemd ExecStart; shell здесь не используется."""
    value = str(value).replace("%", "%%").replace(chr(36), chr(36) * 2)
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + value + '"'


def detect_script_command(script):
    """Определяет команду запуска скрипта по shebang или расширению.

    Возвращает (исполняемый_файл, аргументы_интерпретатора) либо None,
    если надёжно определить способ запуска не удалось.
    """
    script = os.path.abspath(script)
    try:
        with open(script, "r", encoding="utf-8", errors="replace") as f:
            first_line = f.readline(4096).strip()
    except OSError:
        first_line = ""

    if first_line.startswith("#!"):
        try:
            parts = shlex.split(first_line[2:].strip())
        except ValueError:
            parts = []
        if parts:
            interpreter, args = parts[0], parts[1:]
            if os.path.basename(interpreter) == "env":
                args = list(args)
                if args and args[0] == "-S":
                    args.pop(0)
                while args and (args[0].startswith("-") or
                                re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", args[0])):
                    args.pop(0)
                if not args:
                    return None
                interpreter, args = args[0], args[1:]
            resolved = interpreter if os.path.isabs(interpreter) else shutil.which(interpreter)
            if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
                return resolved, args
            return None

    extension = os.path.splitext(script)[1].casefold()
    interpreters = {
        ".py": "python3",
        ".pyw": "python3",
        ".js": "node",
        ".mjs": "node",
        ".cjs": "node",
        ".sh": "bash",
        ".bash": "bash",
        ".php": "php",
        ".pl": "perl",
        ".rb": "ruby",
    }
    interpreter = interpreters.get(extension)
    if interpreter:
        resolved = shutil.which(interpreter)
        if resolved:
            return resolved, []

    if os.path.isfile(script) and os.access(script, os.X_OK):
        return script, []
    return None


def action_new_bot(stdscr):
    run_user = os.environ.get("SUDO_USER", "root")
    try:
        import pwd
        home_dir = pwd.getpwnam(run_user).pw_dir
    except (ImportError, KeyError):
        home_dir = "/home"

    # Основной сценарий — выбрать готовый файл, а не вводить его путь.
    script = browse_path(stdscr, "Выберите скрипт / entrypoint", home_dir)
    if not script:
        return

    base_name = os.path.basename(script)
    suggested_name = re.sub(r"[^A-Za-z0-9_.@-]+", "-", os.path.splitext(base_name)[0]).strip("-._")
    if not suggested_name or not suggested_name[0].isalnum():
        suggested_name = "new-bot"
    name = prompt_line(stdscr, "Короткое имя бота", suggested_name)
    if not name:
        return
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", name) or name.startswith(BOT_PREFIXES):
        message_box(stdscr, "Имя: латинские буквы, цифры, точка, _, @ и дефис; без префикса bot-.", "Некорректное имя")
        return

    unit = f"{PREFIX}{name}.service"
    path = os.path.join(UNIT_DIR, unit)
    if os.path.exists(path):
        message_box(stdscr, f"{unit} уже существует.", "Ошибка")
        return

    desc = prompt_line(stdscr, "Краткое описание", name.replace("-", " ").replace("_", " ").capitalize())
    workdir = os.path.dirname(script) or "/"
    workdir_choice = select_from_list(stdscr, "Рабочая директория", [
        f"Использовать папку скрипта: {workdir}",
        "Выбрать другую папку...",
    ])
    if workdir_choice is None:
        return
    if workdir_choice == 1:
        selected_dir = browse_path(stdscr, "Выберите рабочую директорию", workdir, select_directory=True)
        if selected_dir is None:
            return
        workdir = selected_dir

    user = prompt_line(stdscr, "Пользователь для запуска", run_user)
    detected = detect_script_command(script)
    if detected:
        executable, interpreter_args = detected
        command_preview = " ".join([executable, *interpreter_args, script])
        if not confirm(stdscr, f"Запускать выбранный файл этой командой?\n{command_preview}", "Команда запуска"):
            # Не заставляем пользователя искать бинарник вручную, но оставляем
            # возможность исправить автоматически определённый интерпретатор.
            executable = choose_path(stdscr, "Выбор исполняемого файла", executable,
                                     os.path.dirname(executable) or "/usr/bin")
            interpreter_args = []
    else:
        message_box(stdscr, "Не удалось определить интерпретатор по расширению или shebang. Выберите исполняемый файл вручную.", "Нужен интерпретатор")
        executable = choose_path(stdscr, "Выбор исполняемого файла", "/usr/bin/python3", "/usr/bin")
        interpreter_args = []

    if not desc or "\n" in desc or "\r" in desc:
        message_box(stdscr, "Описание не должно быть пустым или содержать переносы строк.", "Ошибка")
        return
    if not os.path.isabs(script) or not os.path.isfile(script):
        message_box(stdscr, "Скрипт не найден. Нужен существующий абсолютный путь.", "Ошибка")
        return
    if not os.path.isabs(workdir) or not os.path.isdir(workdir):
        message_box(stdscr, "Рабочая директория не найдена.", "Ошибка")
        return
    if not executable or not os.path.isabs(executable) or not os.path.isfile(executable) or not os.access(executable, os.X_OK):
        message_box(stdscr, "Исполняемый файл не найден или не имеет права на выполнение.", "Ошибка")
        return
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", user):
        message_box(stdscr, "Укажите корректное имя пользователя Linux.", "Ошибка")
        return

    command_parts = [executable, *interpreter_args]
    if executable != script:
        command_parts.append(script)
    exec_start = " ".join(systemd_quote_arg(part) for part in command_parts)
    unit_content = (
        "[Unit]\n"
        f"Description={desc}\n"
        "After=network.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={user}\n"
        f"WorkingDirectory={systemd_quote_arg(workdir)}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        f"WantedBy=multi-user.target {TARGET_NAME}\n"
    )

    def create_unit():
        try:
            with open(path, "x", encoding="utf-8") as f:
                f.write(unit_content)
            result = run(["systemd-analyze", "verify", path])
            if result.returncode != 0:
                raise RuntimeError("Проверка systemd unit не пройдена:\n" + result.stderr.strip())
            result = systemctl("daemon-reload")
            if result.returncode != 0:
                raise RuntimeError("daemon-reload: " + result.stderr.strip())
            write_note(unit, f"# {name}\n\nОписание: {desc}\nКоманда: {exec_start}\nРабочая папка: {workdir}\nСоздан: {datetime.now():%Y-%m-%d}\n")
        except Exception:
            if os.path.exists(path):
                os.remove(path)
                systemctl("daemon-reload")
            raise

    try:
        run_with_progress(stdscr, f"Создаю {unit}...", create_unit)
    except Exception as exc:
        message_box(stdscr, str(exc), "Не удалось создать сервис")
        return

    if confirm(stdscr, f"Юнит {unit} создан. Включить автозапуск и запустить сейчас?", "Новый бот"):
        def enable_and_start():
            result = systemctl("enable", unit)
            if result.returncode != 0:
                raise RuntimeError("enable: " + result.stderr.strip())
            result = systemctl("start", unit)
            if result.returncode != 0:
                raise RuntimeError("start: " + result.stderr.strip())

        try:
            run_with_progress(stdscr, f"Запускаю {unit}...", enable_and_start)
            state = wait_for_active_state(stdscr, unit, timeout=3.0)
            if state != "active":
                message_box(stdscr, f"{unit} создан и включён, но не стал active (state={state}). Посмотрите журнал клавишей L.", "Сервис не запустился")
                return
        except Exception as exc:
            message_box(stdscr, f"{unit} создан, но запуск не удался:\n{exc}", "Ошибка запуска")
            return

    message_box(stdscr, f"{unit} создан.", "Готово")

def action_adopt(stdscr):
    all_units = [u for u in list_all_service_units() if not is_bot_unit(u)]
    idx = select_from_list(stdscr, "Выберите сервис для 'усыновления'", all_units)
    if idx is None:
        return
    old_unit = all_units[idx]
    old_path = os.path.join(UNIT_DIR, old_unit)
    if not os.path.isfile(old_path):
        message_box(stdscr, "Файл юнита не найден на диске (возможно, генерируется динамически).", "Ошибка")
        return

    name = prompt_line(stdscr, "Новое короткое имя (без bot-/.service)", short_name(old_unit))
    if not name:
        return
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", name) or name.startswith(BOT_PREFIXES):
        message_box(stdscr, "Имя должно содержать латинские буквы, цифры, точку, _, @ или дефис; без префикса bot-.", "Некорректное имя")
        return
    new_unit = f"{PREFIX}{name}.service"
    new_path = os.path.join(UNIT_DIR, new_unit)
    if os.path.exists(new_path):
        message_box(stdscr, f"{new_unit} уже существует.", "Ошибка")
        return
    desc = prompt_line(stdscr, "Описание (Description=)", get_description(old_unit))
    if not desc or "\n" in desc or "\r" in desc:
        message_box(stdscr, "Описание не должно быть пустым или содержать переносы строк.", "Ошибка")
        return

    with open(old_path, encoding="utf-8") as f:
        content = f.read()

    lines = content.splitlines()
    out_lines = list(lines)

    # Обновляем Description только внутри [Unit].
    unit_start = next((i for i, line in enumerate(out_lines) if line.strip() == "[Unit]"), None)
    if unit_start is None:
        out_lines[0:0] = ["[Unit]"]
        unit_start = 0
    unit_end = next((i for i in range(unit_start + 1, len(out_lines))
                     if out_lines[i].strip().startswith("[") and out_lines[i].strip().endswith("]")), len(out_lines))
    desc_index = next((i for i in range(unit_start + 1, unit_end)
                       if out_lines[i].strip().startswith("Description=")), None)
    if desc_index is None:
        out_lines.insert(unit_start + 1, f"Description={desc}")
    else:
        out_lines[desc_index] = f"Description={desc}"

    # WantedBy должен находиться именно внутри [Install], до следующей секции.
    install_start = next((i for i, line in enumerate(out_lines) if line.strip() == "[Install]"), None)
    if install_start is None:
        out_lines.extend(["", "[Install]", f"WantedBy=multi-user.target {TARGET_NAME}"])
    else:
        install_end = next((i for i in range(install_start + 1, len(out_lines))
                            if out_lines[i].strip().startswith("[") and out_lines[i].strip().endswith("]")), len(out_lines))
        wanted_index = next((i for i in range(install_start + 1, install_end)
                             if out_lines[i].strip().startswith("WantedBy=")), None)
        if wanted_index is None:
            out_lines.insert(install_end, f"WantedBy={TARGET_NAME}")
        else:
            targets = out_lines[wanted_index].partition("=")[2].split()
            if TARGET_NAME not in targets:
                targets.append(TARGET_NAME)
            out_lines[wanted_index] = "WantedBy=" + " ".join(targets)

    was_enabled = is_enabled_state(get_enabled_state(old_unit))
    old_was_active = get_active_state(old_unit) == "active"

    def rollback_new_unit():
        problems = []
        if os.path.exists(new_path):
            stopped = systemctl("stop", new_unit)
            if stopped.returncode != 0:
                problems.append(f"stop {new_unit}: {stopped.stderr.strip()}")
            disabled = systemctl("disable", new_unit)
            if disabled.returncode != 0:
                problems.append(f"disable {new_unit}: {disabled.stderr.strip()}")
            if stopped.returncode == 0:
                try:
                    os.remove(new_path)
                except OSError as exc:
                    problems.append(f"не удалось удалить {new_path}: {exc}")
        result = systemctl("daemon-reload")
        if result.returncode != 0:
            problems.append(f"daemon-reload: {result.stderr.strip()}")
        if old_was_active:
            result = systemctl("start", old_unit)
            if result.returncode != 0:
                problems.append(f"не удалось восстановить {old_unit}: {result.stderr.strip()}")
        return "; ".join(problems)

    def do_adopt():
        try:
            with open(new_path, "x", encoding="utf-8") as f:
                f.write("\n".join(out_lines) + "\n")

            result = run(["systemd-analyze", "verify", new_path])
            if result.returncode != 0:
                raise RuntimeError(f"Проверка нового unit не пройдена: {result.stderr.strip()}")

            result = systemctl("daemon-reload")
            if result.returncode != 0:
                raise RuntimeError(f"daemon-reload: {result.stderr.strip()}")

            if was_enabled:
                result = systemctl("enable", new_unit)
                if result.returncode != 0:
                    raise RuntimeError(f"Не удалось включить {new_unit}: {result.stderr.strip()}")

            result = systemctl("stop", old_unit)
            if result.returncode != 0:
                raise RuntimeError(f"Не удалось остановить {old_unit}: {result.stderr.strip()}")

            result = systemctl("start", new_unit)
            if result.returncode != 0:
                raise RuntimeError(f"Не удалось запустить {new_unit}: {result.stderr.strip()}")
        except Exception as exc:
            rollback_problem = rollback_new_unit()
            if rollback_problem:
                raise RuntimeError(f"{exc}\nПроблемы отката: {rollback_problem}") from exc
            raise

    try:
        run_with_progress(stdscr, f"Переношу {old_unit} в {new_unit}...", do_adopt)
    except Exception as exc:
        message_box(stdscr, f"{exc}\n\nИсходный unit сохранён; откат выполнен насколько возможно.", "Усыновление отменено")
        return

    state = wait_for_active_state(stdscr, new_unit, f"Проверяю запуск {new_unit}...", timeout=5.0)
    if state != "active":
        rollback_problem = rollback_new_unit()
        detail = f"Откат: {rollback_problem}" if rollback_problem else "Новый unit удалён, исходный сервис восстановлен."
        message_box(stdscr, f"{new_unit} не запустился (state={state}).\n{detail}", "Усыновление отменено")
        return

    write_note(new_unit, f"# {name}\n\nОписание: {desc}\nУсыновлён из: {old_unit}\nДата: {datetime.now():%Y-%m-%d}\n")

    old_disable_ok = True
    if was_enabled:
        result = systemctl("disable", old_unit)
        if result.returncode != 0:
            old_disable_ok = False
            message_box(stdscr,
                        f"{new_unit} работает, но автозапуск старого {old_unit} отключить не удалось.\n"
                        "Старый unit нельзя удалять автоматически: сначала устраните эту проблему.\n"
                        f"{result.stderr.strip()}",
                        "Нужно внимание")

    if old_disable_ok and confirm(stdscr,
               f"{new_unit} успешно запущен.\n"
               f"Удалить старый unit-файл {old_unit}?\n"
               f"Перед удалением он будет сохранён в резервную копию.",
               "Усыновление прошло успешно"):
        def cleanup_old():
            backup_dir = os.path.join(NOTES_DIR, "unit-backups")
            os.makedirs(backup_dir, exist_ok=True)
            backup_path = os.path.join(
                backup_dir, f"{old_unit}.{datetime.now():%Y%m%d-%H%M%S-%f}.bak"
            )
            shutil.copy2(old_path, backup_path)
            os.remove(old_path)
            result = systemctl("daemon-reload")
            if result.returncode != 0:
                shutil.copy2(backup_path, old_path)
                systemctl("daemon-reload")
                raise RuntimeError(f"Ошибка daemon-reload. Старый unit восстановлен: {backup_path}")
            return backup_path
        try:
            backup_path = run_with_progress(stdscr, f"Удаляю старый {old_unit}...", cleanup_old)
            message_box(stdscr, f"{old_unit} удалён.\nРезервная копия: {backup_path}", "Готово")
        except Exception as exc:
            message_box(stdscr, str(exc), "Старый unit сохранён")
    else:
        suffix = (" Старый unit оставлен включённым: проверьте автозапуск вручную."
                  if not old_disable_ok else
                  " Старый unit-файл оставлен на диске и отключён от автозапуска (если был включён).")
        message_box(stdscr, f"Готово: {old_unit} заменён на {new_unit}.{suffix}", "Готово")


# ---------------------------------------------------------------------------
# Главный экран
# ---------------------------------------------------------------------------

def filter_rows(rows, query):
    query = query.casefold().strip()
    if not query:
        return rows
    return [r for r in rows if query in " ".join(
        str(r.get(k, "")) for k in ("name", "unit", "desc", "active", "enabled", "aliases")
    ).casefold()]


def draw_table(stdscr, rows, selected, top, filter_query=""):
    """Dashboard: таблица слева и контекст выбранной службы справа на широких экранах."""
    max_y, max_x = stdscr.getmaxyx()
    stdscr.erase()
    if max_y < 16 or max_x < 50:
        stdscr.addstr(0, 0, "Окно слишком маленькое. Увеличьте размер терминала.", curses.A_BOLD)
        stdscr.refresh()
        return top

    wide = max_x >= 100
    split_x = int(max_x * 0.58) if wide else max_x - 1
    # Нижняя панель занимает четыре строки: по две строки на каждую кнопку.
    footer_top = max_y - 7
    stdscr.box()
    title = " BOT-CONTROL  /  SYSTEMD DASHBOARD "
    stdscr.addstr(1, 2, title[:max_x - 5], curses.color_pair(COLOR_HEADER) | curses.A_BOLD)
    if max_x >= 90:
        stdscr.addstr(1, max_x - 17, " LIVE · TUI ", curses.color_pair(COLOR_ACTIVE) | curses.A_BOLD)

    active_count = sum(1 for r in rows if r["active"] == "active")
    failed_count = sum(1 for r in rows if r["active"] == "failed")
    # Равномерно разделённые показатели вместо длинной слитной строки.
    stats = [
        (f"СЕРВИСЫ  {len(rows)}", curses.A_BOLD),
        (f"РАБОТАЮТ  {active_count}", curses.color_pair(COLOR_ACTIVE) | curses.A_BOLD),
        (f"ОШИБКИ  {failed_count}", curses.color_pair(COLOR_FAILED) | curses.A_BOLD),
    ]
    x = 2
    for label, attr in stats:
        if x >= max_x - 4:
            break
        stdscr.addstr(2, x, label[:max_x - x - 2], attr)
        x += len(label) + 4
    filter_label = (f"ПОИСК: {filter_query}" if filter_query
                    else "ПОИСК: нет   ·   / открыть   ·   F сбросить")
    stdscr.addstr(3, 2, filter_label[:max_x - 4],
                  curses.color_pair(COLOR_ENABLED) | curses.A_BOLD if filter_query else curses.A_DIM)
    stdscr.hline(4, 1, curses.ACS_HLINE, max_x - 2)

    if wide:
        stdscr.vline(5, split_x, curses.ACS_VLINE, max_y - 9)
        list_width = split_x - 4
        name_w = min(24, max(12, list_width // 3))
        state_w = 12
        enabled_w = 11
        stdscr.addstr(5, 2, " СЛУЖБА", curses.A_BOLD | curses.A_UNDERLINE)
        stdscr.addstr(5, 2 + name_w + 1, "СОСТОЯНИЕ", curses.A_BOLD | curses.A_UNDERLINE)
        stdscr.addstr(5, 2 + name_w + state_w + 2, "АВТО", curses.A_BOLD | curses.A_UNDERLINE)
    else:
        name_w, state_w, enabled_w = 18, 13, 14
        desc_w = max(8, max_x - name_w - state_w - enabled_w - 10)
        header = f" {'ИМЯ':<{name_w}} {'СОСТОЯНИЕ':<{state_w}} {'АВТОЗАПУСК':<{enabled_w}} ОПИСАНИЕ"
        stdscr.addstr(5, 2, header[:max_x - 4], curses.A_BOLD | curses.A_UNDERLINE)

    visible_rows = max(1, footer_top - 7)
    selected = min(selected, max(0, len(rows) - 1))
    if selected < top:
        top = selected
    elif selected >= top + visible_rows:
        top = selected - visible_rows + 1
    top = max(0, min(top, max(0, len(rows) - visible_rows)))

    if not rows:
        empty_text = ("По этому фильтру ничего не найдено." if filter_query
                      else "Сервисы bot-, bot_ и bot. не найдены. Нажмите [N], чтобы создать новый.")
        stdscr.addstr(7, 4, empty_text[:max_x - 8], curses.color_pair(COLOR_INACTIVE))
    else:
        for row_i in range(visible_rows):
            i = top + row_i
            if i >= len(rows):
                break
            r = rows[i]
            y = 6 + row_i
            selected_row = i == selected
            line_attr = curses.color_pair(COLOR_SELECTED) | curses.A_BOLD if selected_row else curses.A_NORMAL
            active_color = COLOR_ACTIVE if r["active"] == "active" else (
                COLOR_FAILED if r["active"] == "failed" else COLOR_INACTIVE
            )
            enabled_color = COLOR_ENABLED if is_enabled_state(r["enabled"]) else COLOR_DIM
            stdscr.addstr(y, 2, " " * (split_x - 4 if wide else max_x - 4), line_attr)
            stdscr.addstr(y, 3, r["name"][:name_w].ljust(name_w), line_attr)
            state_x = 2 + name_w + 1 if wide else 2 + name_w + 2
            stdscr.addstr(y, state_x, r["active"][:state_w].ljust(state_w),
                          line_attr if selected_row else curses.color_pair(active_color))
            if wide:
                enabled_x = state_x + state_w + 1
                stdscr.addstr(y, enabled_x, ("ON" if is_enabled_state(r["enabled"]) else "OFF").ljust(enabled_w),
                              line_attr if selected_row else curses.color_pair(enabled_color))
            else:
                enabled_x = state_x + state_w + 1
                stdscr.addstr(y, enabled_x, r["enabled"][:enabled_w].ljust(enabled_w),
                              line_attr if selected_row else curses.color_pair(enabled_color))
                desc_x = enabled_x + enabled_w + 1
                stdscr.addstr(y, desc_x, (r["desc"] or "")[:desc_w], line_attr)

    if wide:
        panel_x = split_x + 2
        panel_w = max_x - panel_x - 3
        panel_title = " ВЫБРАННАЯ СЛУЖБА "
        stdscr.addstr(5, panel_x, panel_title[:panel_w], curses.A_BOLD | curses.A_UNDERLINE)
        if rows:
            current = rows[selected]
            state = current["active"]
            state_color = COLOR_ACTIVE if state == "active" else (
                COLOR_FAILED if state == "failed" else COLOR_INACTIVE
            )
            details = [
                ("ИМЯ", current["name"]),
                ("UNIT", current["unit"]),
                ("СОСТОЯНИЕ", state.upper()),
                ("АВТОЗАПУСК", current["enabled"]),
                ("АЛИАСЫ", ", ".join(current.get("aliases", [])) or "Не заданы"),
                ("ОПИСАНИЕ", current["desc"] or "Нет описания"),
            ]
            log_header_y = footer_top - 8
            y = 7
            for label, value in details:
                if y >= log_header_y - 1:
                    break
                text_value = f"{label}: {value}"
                chunks = textwrap.wrap(text_value, max(8, panel_w)) or [""]
                attr = curses.color_pair(state_color) | curses.A_BOLD if label == "СОСТОЯНИЕ" else curses.A_NORMAL
                for chunk in chunks:
                    if y >= log_header_y - 1:
                        break
                    stdscr.addstr(y, panel_x, chunk[:panel_w], attr)
                    y += 1
            # Журнал закреплён внизу панели. Текст активной службы светлый,
            # неактивной — приглушённый; детали выше не перекрывают этот блок.
            if log_header_y > 7:
                stdscr.addstr(log_header_y, panel_x, "ПОСЛЕДНИЕ СТРОКИ ЖУРНАЛА",
                              curses.A_BOLD | curses.A_UNDERLINE)
                log_attr = curses.A_NORMAL if state == "active" else curses.A_DIM
                log_lines = recent_log_lines(current["unit"], 5)
                for offset, line in enumerate(log_lines[:5], start=1):
                    log_y = log_header_y + offset
                    if log_y >= footer_top - 1:
                        break
                    stdscr.addstr(log_y, panel_x, line[:panel_w], log_attr)
            if y < footer_top - 2:
                stdscr.addstr(y, panel_x, "D — подробные свойства", curses.A_DIM)
        else:
            stdscr.addstr(8, panel_x, "Нет выбранной службы.", curses.A_DIM)

    stdscr.hline(footer_top, 1, curses.ACS_HLINE, max_x - 2)
    buttons = [
        ("F1", "Помощь"), ("F2", "Пуск/Стоп"), ("F3", "Рестарт"),
        ("F4", "Детали"), ("F5", "Журнал"), ("F6", "Автозап."),
        ("F7", "Алиасы"), ("F8", "Поиск"), ("F9", "Новый"),
        ("F10", "Усынов."), ("F11", "Удалить"), ("F12", "Выход"),
    ]
    cell_w = max(1, (max_x - 4) // 6)
    for i, (key, label) in enumerate(buttons):
        group_row = i // 6
        col = 2 + (i % 6) * cell_w
        top_y = footer_top + 1 + group_row * 2
        attr = curses.color_pair(COLOR_FKEY) | curses.A_BOLD
        try:
            # Одна строка текста на широкой двухстрочной кнопке.
            # Вторая строка — дополнительная область для удобного клика.
            button_text = f" {key} {label}"
            stdscr.addstr(top_y, col, button_text[:cell_w].ljust(cell_w), attr)
            stdscr.addstr(top_y + 1, col, " " * cell_w, attr)
        except curses.error:
            pass
    stdscr.refresh()
    return top

def main(stdscr):
    curses.curs_set(0)
    init_colors()
    stdscr.keypad(True)
    try:
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
    except curses.error:
        pass

    if os.geteuid() != 0:
        message_box(stdscr,
                    "Утилита запущена не от root.\n"
                    "Управление systemd-юнитами и запись unit-файлов требуют прав root.\n"
                    "Перезапустите: sudo python3 botctl.py\n\n"
                    "Продолжаю в режиме только для чтения — часть действий будет недоступна.",
                    "Внимание")

    can_manage = os.geteuid() == 0
    if can_manage:
        ensure_target()
        ensure_notes_dir()

    all_rows = collect_rows()
    filter_query = ""
    rows = filter_rows(all_rows, filter_query)
    selected = 0
    top = 0

    while True:
        top = draw_table(stdscr, rows, selected, top, filter_query)
        ch = stdscr.getch()
        if ch == curses.KEY_MOUSE:
            try:
                _, mx, my, _, state = curses.getmouse()
                screen_y, screen_x = stdscr.getmaxyx()
                wheel_up = state & (
                    getattr(curses, "BUTTON4_PRESSED", 0)
                    | getattr(curses, "BUTTON4_CLICKED", 0)
                )
                wheel_down = state & (
                    getattr(curses, "BUTTON5_PRESSED", 0)
                    | getattr(curses, "BUTTON5_CLICKED", 0)
                )
                if wheel_up or wheel_down:
                    if rows:
                        selected = max(0, selected - 1) if wheel_up else min(len(rows) - 1, selected + 1)
                    continue

                click_mask = (
                    getattr(curses, "BUTTON1_CLICKED", 0)
                    | getattr(curses, "BUTTON1_DOUBLE_CLICKED", 0)
                )
                if state & click_mask:
                    double_click = bool(state & getattr(curses, "BUTTON1_DOUBLE_CLICKED", 0))
                    if screen_y - 6 <= my < screen_y - 2:
                        cell_w = max(1, (screen_x - 4) // 6)
                        col = (mx - 2) // cell_w
                        row = (my - (screen_y - 6)) // 2
                        index = row * 6 + col
                        if 0 <= index < 12:
                            ch = curses.KEY_F0 + (index + 1)
                        else:
                            continue
                    elif 6 <= my < screen_y - 8 and mx < (int(screen_x * 0.58) if screen_x >= 100 else screen_x):
                        clicked = top + my - 6
                        if 0 <= clicked < len(rows):
                            selected = clicked
                            if double_click:
                                ch = 10
                            else:
                                continue
                        else:
                            continue
                    else:
                        continue
                else:
                    continue
            except curses.error:
                continue

        if ch in (ord("q"), ord("Q"), curses.KEY_F0 + (12)):
            break

        elif ch in (curses.KEY_F1, ord("?")):
            show_help(stdscr)
        elif ch == curses.KEY_F0 + (8):
            filter_query = prompt_line(stdscr, "Фильтр (имя, unit, описание, статус)", filter_query)
            rows = filter_rows(all_rows, filter_query)
            selected = top = 0
        elif ch == curses.KEY_F0 + (9):
            if can_manage:
                action_new_bot(stdscr)
                all_rows = collect_rows()
                rows = filter_rows(all_rows, filter_query)
                selected = min(selected, max(0, len(rows) - 1))
            else:
                message_box(stdscr, "Создание и изменение сервисов требует запуска через sudo.", "Только чтение")
        elif ch == curses.KEY_F0 + (10):
            if can_manage:
                action_adopt(stdscr)
                all_rows = collect_rows()
                rows = filter_rows(all_rows, filter_query)
                selected = min(selected, max(0, len(rows) - 1))
            else:
                message_box(stdscr, "Усыновление сервисов требует запуска через sudo.", "Только чтение")

        elif ch in (curses.KEY_UP, ord("k")):
            selected = max(0, selected - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            selected = min(max(0, len(rows) - 1), selected + 1)

        elif ch == ord("/"):
            filter_query = prompt_line(stdscr, "Фильтр (имя, описание, статус)", filter_query)
            rows = filter_rows(all_rows, filter_query)
            selected = top = 0

        elif ch in (ord("f"), ord("F")):
            filter_query = ""
            rows = filter_rows(all_rows, filter_query)
            selected = top = 0

        elif ch in (ord("r"), ord("R")):
            all_rows = collect_rows()
            rows = filter_rows(all_rows, filter_query)
            selected = min(selected, max(0, len(rows) - 1))

        elif ch in (ord("n"), ord("N")):
            if can_manage:
                action_new_bot(stdscr)
                all_rows = collect_rows()
                rows = filter_rows(all_rows, filter_query)
                selected = min(selected, max(0, len(rows) - 1))
            else:
                message_box(stdscr, "Создание и изменение сервисов требует запуска через sudo.", "Только чтение")

        elif ch in (ord("a"), ord("A")):
            if can_manage:
                action_adopt(stdscr)
                all_rows = collect_rows()
                rows = filter_rows(all_rows, filter_query)
                selected = min(selected, max(0, len(rows) - 1))
            else:
                message_box(stdscr, "Усыновление сервисов требует запуска через sudo.", "Только чтение")

        elif rows:
            unit = rows[selected]["unit"]
            if ch in (10, 13, ord(" "), curses.KEY_F0 + (2)):
                if can_manage:
                    action_toggle_active(stdscr, unit)
                    all_rows = collect_rows()
                    rows = filter_rows(all_rows, filter_query)
                    selected = min(selected, max(0, len(rows) - 1))
                else:
                    message_box(stdscr, "Управление сервисами требует запуска через sudo.", "Только чтение")
            elif ch in (ord("p"), ord("P"), curses.KEY_F0 + (3)):
                if can_manage:
                    action_restart(stdscr, unit)
                    all_rows = collect_rows()
                    rows = filter_rows(all_rows, filter_query)
                    selected = min(selected, max(0, len(rows) - 1))
                else:
                    message_box(stdscr, "Перезапуск сервисов требует запуска через sudo.", "Только чтение")
            elif ch in (ord("e"), ord("E"), curses.KEY_F0 + (6)):
                if can_manage:
                    action_toggle_enabled(stdscr, unit)
                    all_rows = collect_rows()
                    rows = filter_rows(all_rows, filter_query)
                    selected = min(selected, max(0, len(rows) - 1))
                else:
                    message_box(stdscr, "Изменение автозапуска требует запуска через sudo.", "Только чтение")
            elif ch in (ord("i"), ord("I")):
                if can_manage:
                    action_edit_description(stdscr, unit)
                    all_rows = collect_rows()
                    rows = filter_rows(all_rows, filter_query)
                    selected = min(selected, max(0, len(rows) - 1))
                else:
                    message_box(stdscr, "Редактирование заметок требует запуска через sudo.", "Только чтение")
            elif ch == curses.KEY_F0 + (7):
                if can_manage:
                    action_edit_aliases(stdscr, unit)
                    all_rows = collect_rows()
                    rows = filter_rows(all_rows, filter_query)
                    selected = min(selected, max(0, len(rows) - 1))
                else:
                    message_box(stdscr, "Изменение алиасов требует запуска через sudo.", "Только чтение")
            elif ch in (ord("d"), ord("D"), curses.KEY_F0 + (4)):
                show_details(stdscr, unit)
            elif ch in (ord("l"), ord("L"), curses.KEY_F0 + (5)):
                show_logs(stdscr, unit)
            elif ch in (curses.KEY_DC, ord("x"), ord("X"), curses.KEY_F0 + (11)):
                if can_manage:
                    action_remove(stdscr, unit)
                    all_rows = collect_rows()
                    rows = filter_rows(all_rows, filter_query)
                    selected = min(selected, max(0, len(rows) - 1))
                else:
                    message_box(stdscr, "Удаление сервисов требует запуска через sudo.", "Только чтение")


def cli_report(no_color=False):
    """Headless-режим: печатает текущий статус всех bot-сервисов (bot-, bot_ и bot.) в виде
    простых цветных строк, пригодных для вставки в bash-скрипты (например
    start_choice.sh при логине/SSH). Не требует root — is-active читается
    без привилегий. Список берётся динамически из systemd, поэтому при
    добавлении/переименовании/удалении бота через сам botctl вывод сразу
    отражает актуальное положение дел, без правки bash-скрипта."""
    if no_color:
        GREEN = RED = YELLOW = NC = ""
    else:
        GREEN = "\033[0;32m"
        RED = "\033[0;31m"
        YELLOW = "\033[0;33m"
        NC = "\033[0m"

    units = list_bot_units()
    if not units:
        prefixes = ", ".join(BOT_PREFIXES)
        print(f"{YELLOW}Сервисы с префиксами {prefixes} не найдены.{NC}")
        return

    for unit in units:
        label = get_description(unit) or short_name(unit)
        state = get_active_state(unit)
        if state == "active":
            print(f"{label} ({unit}) работает: {GREEN}OK{NC}")
        elif state == "failed":
            print(f"{label} ({unit}): {RED}ОШИБКА (failed){NC}")
        elif state == "activating":
            print(f"{label} ({unit}): {YELLOW}ЗАПУСКАЕТСЯ...{NC}")
        else:
            print(f"{label} ({unit}): {RED}НЕ РАБОТАЕТ{NC}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--report", "-r", "--status"):
        cli_report(no_color="--no-color" in sys.argv)
        sys.exit(0)

    locale.setlocale(locale.LC_ALL, "")
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass
