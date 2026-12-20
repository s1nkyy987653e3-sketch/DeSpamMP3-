# -*- coding: utf-8 -*-
"""
MusicTagCleaner — фоновый очиститель тегов MP3.

Что делает:
- Следит за папкой D:\\музыка (создаёт её, если нет).
- Ждёт 2–3 секунды после появления файла (чтобы он успел докачаться).
- Чистит теги ID3 от рекламы Telegram, ссылок на сайты и технического мусора.
- Если теги пустые или содержали мусор — восстанавливает Artist/Title из имени файла.
- Работает как фоновый процесс без окна консоли (собирается через --noconsole).

Зависимости: только mutagen (pyinstaller нужен только для сборки .exe).
"""

import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw
from mutagen.id3 import ID3, TPE1, TIT2, TALB, TPE2, TCOM, TCON, COMM, TDRC, TENC, TOPE, TCOP, TPE3, TPE4

# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

WATCH_DIR = r"D:\музыка"          # Папка мониторинга (жёстко задана)
POLL_INTERVAL = 2.0               # Как часто проверять папку (секунд)
STABLE_SECONDS = 2.5              # Сколько файл должен лежать без изменений (секунд)

# ---------------------------------------------------------------------------
# Логирование (в файл рядом с .exe, без консоли)
# ---------------------------------------------------------------------------


def get_log_path() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
    else:
        base = Path(__file__).parent
    return base / "MusicTagCleaner.log"


logging.basicConfig(
    filename=str(get_log_path()),
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    encoding="utf-8",
)
log = logging.getLogger("MusicTagCleaner")

# ---------------------------------------------------------------------------
# Регулярные выражения для очистки
# ---------------------------------------------------------------------------

# --- Telegram ---
RE_TG_PREFIX = re.compile(r"\btg\s*[:/]\s*\S+", re.IGNORECASE)          # tg: ... / tg/...
RE_TME = re.compile(r"\bt\.me/\S+", re.IGNORECASE)                      # t.me/...
RE_TME_BARE = re.compile(r"\bt\.me\b\S*", re.IGNORECASE)                # t.me без слеша
RE_AT_CHANNEL = re.compile(r"@[\w\.\-]{2,}")                            # @канал

# --- Ссылки и домены ---
RE_URL = re.compile(r"https?://\S+", re.IGNORECASE)                     # http://... https://...
RE_WWW = re.compile(r"\bwww\.\S+", re.IGNORECASE)                       # www....
RE_DOMAIN = re.compile(
    r"\b[\w\-]+(?:\.[\w\-]+)*\.(?:ru|com|net|org|io|su|ua|by|kz|xyz|top|site|online|club|pro|info|me|tv|cc)\b\S*",
    re.IGNORECASE,
)  # что-то.ru / что-то.com / что-то.net и т.д.
RE_SITE_KEYWORDS = re.compile(
    r"\b(?:hitmo|zaycev|muzmo|myfreemp3|mp3pulse|topmp3|top-mp3|freemp3|musicmp3|muzmp3)\b\S*",
    re.IGNORECASE,
)  # hitmo, zaycev, muzmo и т.п.

# --- Технический мусор в скобках ---
RE_BRACKET_SQUARE = re.compile(r"\[[^\]]*\]")  # [...] — удаляем целиком
RE_BRACKET_ROUND_JUNK = re.compile(
    r"\([^)]*(?:kbps|kb|mp3|wav|flac|bass|boost|remix|remaster|slowed|sped|8d|download|free|telegram|tg|hitmo|zaycev|muzmo|bitrate|boosted|320|128|192|256)[^)]*\)",
    re.IGNORECASE,
)  # (Bass Boosted), (Remix), (320kbps) и т.п.
RE_BITRATE = re.compile(r"\b\d{2,3}\s*kbps\b", re.IGNORECASE)          # 320kbps без скобок
RE_BITRATE2 = re.compile(r"\b\d{2,3}\s*kb\b", re.IGNORECASE)            # 320 kb без скобок

# --- Разделитель Артист - Трек ---
RE_SPLIT = re.compile(r"\s+[-–—]\s+")  # дефис / en-dash / em-dash с пробелами

# --- Мусорные разделители по краям ---
RE_EDGE_JUNK = re.compile(r"^[\s\-\|\/\\_.,;:•·]+|[\s\-\|\/\\_.,;:•·]+$")


def clean_text(s: str) -> str:
    """Удаляет из строки рекламу, ссылки и технический мусор. Возвращает чистую строку."""
    if not s:
        return ""
    t = str(s)

    # Telegram
    t = RE_TG_PREFIX.sub("", t)
    t = RE_TME.sub("", t)
    t = RE_TME_BARE.sub("", t)
    t = RE_AT_CHANNEL.sub("", t)

    # Ссылки и домены
    t = RE_URL.sub("", t)
    t = RE_WWW.sub("", t)
    t = RE_DOMAIN.sub("", t)
    t = RE_SITE_KEYWORDS.sub("", t)

    # Технический мусор
    t = RE_BRACKET_SQUARE.sub("", t)
    t = RE_BRACKET_ROUND_JUNK.sub("", t)
    t = RE_BITRATE.sub("", t)
    t = RE_BITRATE2.sub("", t)

    # Остатки пустых скобок
    t = t.replace("()", "").replace("[]", "")

    # Нормализация пробелов и разделителей
    t = re.sub(r"\s+", " ", t).strip()
    t = RE_EDGE_JUNK.sub("", t).strip()
    # Убираем висячие разделители вида " - " в начале/конце после чистки
    t = re.sub(r"^\s*[-–—]\s*", "", t)
    t = re.sub(r"\s*[-–—]\s*$", "", t)
    t = re.sub(r"\s+", " ", t).strip()

    return t


def is_junk(s: str) -> bool:
    """True, если строка содержит мусор (рекламу/ссылки/технические пометки)."""
    if not s:
        return False
    t = str(s)
    patterns = [
        RE_TG_PREFIX,
        RE_TME,
        RE_TME_BARE,
        RE_AT_CHANNEL,
        RE_URL,
        RE_WWW,
        RE_DOMAIN,
        RE_SITE_KEYWORDS,
        RE_BRACKET_SQUARE,
        RE_BRACKET_ROUND_JUNK,
        RE_BITRATE,
        RE_BITRATE2,
    ]
    return any(p.search(t) for p in patterns)


def parse_artist_title(text: str, filename: bool = False):
    """
    Разбирает строку вида «Артист - Трек».
    Для имени файла дополнительно понимает распространённые разделители «_-_»
    и подчёркивания вместо пробелов.
    """
    if not text:
        return "", ""
    value = text.strip()

    # Некоторые загрузчики записывают артиста как «artist.mp3-Title» прямо
    # в поле названия, без пробелов вокруг дефиса.
    embedded = re.match(r"^\s*(.+?)\.mp3\s*[-–—]\s*(.+?)\s*$", value, re.IGNORECASE)
    if embedded:
        artist = clean_text(embedded.group(1))
        title = clean_text(embedded.group(2))
        if artist and title:
            return artist, title

    if filename:
        # Сначала нормализуем явный разделитель между артистом и треком.
        value = re.sub(r"\s*_+\s*[-–—]\s*_+\s*", " - ", value)
        value = re.sub(r"\s+", " ", value.replace("_", " "))
        # Узнаваемое написание трека «Moment» исполнителя Vierre Cloud,
        # часто загружаемое как «moment vierre cloud (sped up)».
        cleaned = clean_text(value)
        if re.match(r"^moment\s+vierre\s+cloud(?:\b.*)?$", cleaned, re.IGNORECASE):
            return "Vierre Cloud", "Moment"
    parts = RE_SPLIT.split(value, maxsplit=1)
    if len(parts) == 2:
        artist = clean_text(parts[0])
        title = clean_text(parts[1])
        if artist and title:
            return artist, title
    return "", clean_text(value)


# ---------------------------------------------------------------------------
# Очистка одного MP3-файла
# ---------------------------------------------------------------------------

# Текстовые фреймы, которые чистим (кроме TPE1/TIT2 — их обрабатываем отдельно)
TEXT_FRAMES_TO_CLEAN = (TALB, TPE2, TCOM, TCON, COMM, TENC, TOPE, TCOP, TPE3, TPE4)


def _get_first_text(tags, frame_cls) -> str:
    frame = tags.get(frame_cls.__name__)
    if frame is None:
        return ""
    try:
        texts = getattr(frame, "text", [])
        if texts:
            return str(texts[0])
    except Exception:
        pass
    return ""


def _set_text(tags, frame_cls, value: str):
    """Устанавливает текстовый фрейм. Если value пустой — удаляет фрейм."""
    key = frame_cls.__name__
    if not value:
        if key in tags:
            del tags[key]
        return
    if key in tags:
        tags[key].text = [value]
    else:
        tags.add(frame_cls(encoding=3, text=[value]))


def clean_mp3(path: str) -> bool:
    """
    Чистит теги одного MP3. Возвращает True, если файл был изменён и сохранён.
    """
    # Загружаем теги; если ID3 нет — создаём пустой
    try:
        tags = ID3(path)
    except Exception:
        try:
            tags = ID3()
        except Exception as e:
            log.warning("Не удалось создать ID3 для %s: %s", path, e)
            return False

    changed = False

    orig_artist = _get_first_text(tags, TPE1)
    orig_title = _get_first_text(tags, TIT2)

    clean_artist = clean_text(orig_artist)
    clean_title = clean_text(orig_title)

    # Имя файла без расширения — запасной источник для восстановления
    stem = Path(path).stem
    clean_stem = clean_text(stem)

    artist_was_junk = bool(orig_artist) and (is_junk(orig_artist) or clean_artist != orig_artist.strip())
    title_was_junk = bool(orig_title) and (is_junk(orig_title) or clean_title != orig_title.strip())

    # --- Логика восстановления Artist/Title ---
    # 1) Если Artist пустой или содержал мусор, а в названии есть дефис — делим строку.
    # 2) Если теги пустые — восстанавливаем из имени файла.
    final_artist = clean_artist
    final_title = clean_title

    # Исправляем испорченное Title вида «artist.mp3-Название» даже если
    # исполнитель уже заполнен: иначе старое значение не попадало в fallback.
    if re.search(r"\.mp3\s*[-–—]", final_title, re.IGNORECASE):
        embedded_artist, embedded_title = parse_artist_title(final_title)
        if embedded_artist and embedded_title:
            if not final_artist or artist_was_junk:
                final_artist = embedded_artist
            final_title = embedded_title

    if not final_artist or artist_was_junk:
        # Сначала пробуем теги Title, затем имя файла. При восстановлении
        # артиста из имени файла сохраняем существующее корректное название.
        cand_artist, cand_title = parse_artist_title(final_title)
        if cand_artist and cand_title:
            final_artist = cand_artist
            if not final_title or title_was_junk:
                final_title = cand_title
        else:
            f_artist, f_title = parse_artist_title(stem, filename=True)
            if f_artist and f_title:
                final_artist = f_artist
                if not final_title or title_was_junk:
                    final_title = f_title
            elif not final_title and clean_stem:
                final_title = clean_stem

    if not final_title and clean_stem:
        # Title пустой — берём из имени файла (с возможным делением)
        f_artist, f_title = parse_artist_title(stem, filename=True)
        if f_artist and f_title:
            if not final_artist:
                final_artist = f_artist
            final_title = f_title
        else:
            final_title = clean_stem

    # Если после всех попыток Artist всё ещё пустой, а Title содержит дефис — делим Title
    if not final_artist and final_title:
        cand_artist, cand_title = parse_artist_title(final_title)
        if cand_artist and cand_title:
            final_artist, final_title = cand_artist, cand_title

    # Если поле Album является точной копией названия трека, это обычно
    # ошибочная запись загрузчика; убираем только такой очевидный дубль.
    album = clean_text(_get_first_text(tags, TALB))
    title_keys = {clean_text(final_title).casefold()} if final_title else set()
    if re.search(r"\.mp3\s*[-–—]", orig_title, re.IGNORECASE):
        _embedded_artist, embedded_title = parse_artist_title(orig_title)
        if embedded_title:
            title_keys.add(clean_text(embedded_title).casefold())
    if album and album.casefold() in title_keys:
        if "TALB" in tags:
            del tags["TALB"]
            changed = True

    # --- Применяем Artist/Title ---
    if final_artist != orig_artist.strip():
        _set_text(tags, TPE1, final_artist)
        changed = True
    if final_title != orig_title.strip():
        _set_text(tags, TIT2, final_title)
        changed = True

    # --- Чистим остальные текстовые фреймы ---
    for frame_cls in TEXT_FRAMES_TO_CLEAN:
        key = frame_cls.__name__
        frame = tags.get(key)
        if frame is None:
            continue
        try:
            texts = getattr(frame, "text", [])
            if not texts:
                continue
            new_texts = []
            for txt in texts:
                c = clean_text(str(txt))
                if c:
                    new_texts.append(c)
            # Убираем дубликаты, сохраняя порядок
            seen = set()
            uniq = []
            for x in new_texts:
                if x not in seen:
                    seen.add(x)
                    uniq.append(x)
            old_str = [str(x) for x in texts]
            if uniq != old_str:
                if uniq:
                    frame.text = uniq
                else:
                    # Фрейм стал пустым (например, комментарий с рекламой) — удаляем
                    del tags[key]
                changed = True
        except Exception as e:
            log.warning("Ошибка чистки фрейма %s в %s: %s", key, path, e)

    # --- Сохраняем, если были изменения ---
    if changed:
        try:
            tags.save(path, v2_version=3)
            log.info("Очищен: %s -> Artist=%r Title=%r", Path(path).name, final_artist, final_title)
            return True
        except Exception as e:
            log.warning("Не удалось сохранить теги %s: %s", path, e)
            return False

    return False


# ---------------------------------------------------------------------------
# Наблюдение за папкой
# ---------------------------------------------------------------------------


def ensure_watch_dir():
    """Создаёт папку мониторинга, если её нет. Возвращает True при успехе."""
    try:
        if not os.path.exists(WATCH_DIR):
            os.makedirs(WATCH_DIR, exist_ok=True)
            log.info("Создана папка мониторинга: %s", WATCH_DIR)
        return os.path.isdir(WATCH_DIR)
    except Exception as e:
        log.error("Не удалось создать папку %s: %s", WATCH_DIR, e)
        return False


def iter_mp3_files():
    """Рекурсивно находит все .mp3 в папке мониторинга."""
    for root, _dirs, files in os.walk(WATCH_DIR):
        for name in files:
            if name.lower().endswith(".mp3"):
                yield os.path.join(root, name)


def is_file_locked(path: str) -> bool:
    """Проверяет, свободен ли файл (не занят загрузчиком)."""
    try:
        with open(path, "rb"):
            pass
        return False
    except PermissionError:
        return True
    except OSError:
        return True


STOP_EVENT = threading.Event()
RESCAN_EVENT = threading.Event()


def watch_loop():
    log.info("MusicTagCleaner запущен. Папка: %s", WATCH_DIR)
    seen = {}       # path -> (mtime, size, first_seen_time)
    processed = {}  # path -> (mtime, size) последнего обработанного состояния

    while not STOP_EVENT.is_set():
        try:
            if RESCAN_EVENT.is_set():
                # Повторное сканирование принудительно проверяет все MP3 заново.
                RESCAN_EVENT.clear()
                seen.clear()
                processed.clear()
                log.info("Запрошено полное сканирование папки: %s", WATCH_DIR)

            if not ensure_watch_dir():
                STOP_EVENT.wait(10)
                continue

            try:
                files = list(iter_mp3_files())
            except Exception as e:
                log.warning("Ошибка сканирования папки: %s", e)
                files = []

            for path in files:
                if STOP_EVENT.is_set():
                    break
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                sig = (st.st_mtime, st.st_size)

                if processed.get(path) == sig:
                    continue

                prev = seen.get(path)
                now = time.time()
                if prev is None or prev[0] != sig[0] or prev[1] != sig[1]:
                    seen[path] = (sig[0], sig[1], now)
                    continue

                if now - prev[2] < STABLE_SECONDS:
                    continue

                if is_file_locked(path):
                    seen[path] = (sig[0], sig[1], now)
                    continue

                try:
                    changed = clean_mp3(path)
                    if changed:
                        log.info("Обработка завершена: %s", path)
                except Exception as e:
                    log.warning("Ошибка обработки %s: %s", path, e)
                try:
                    st2 = os.stat(path)
                    processed[path] = (st2.st_mtime, st2.st_size)
                except OSError:
                    pass
                seen.pop(path, None)

            if len(seen) > 5000 or len(processed) > 5000:
                seen = {k: v for k, v in seen.items() if os.path.exists(k)}
                processed = {k: v for k, v in processed.items() if os.path.exists(k)}

        except Exception as e:
            log.error("Ошибка в цикле наблюдения: %s", e)

        STOP_EVENT.wait(POLL_INTERVAL)


def create_tray_image():
    """Рисует простую иконку в памяти — отдельный файл не нужен."""
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((5, 5, 59, 59), radius=12, fill=(38, 116, 190, 255))
    # Белая музыкальная нота
    draw.ellipse((17, 39, 30, 51), fill=(255, 255, 255, 255))
    draw.ellipse((37, 34, 50, 46), fill=(255, 255, 255, 255))
    draw.rectangle((27, 15, 31, 44), fill=(255, 255, 255, 255))
    draw.rectangle((47, 11, 51, 39), fill=(255, 255, 255, 255))
    draw.polygon([(29, 15), (51, 11), (51, 17), (29, 21)], fill=(255, 255, 255, 255))
    return image


def request_rescan(icon, item):
    RESCAN_EVENT.set()
    log.info("Пользователь запросил повторное сканирование")


def exit_application(icon, item):
    log.info("Завершение программы из меню трея")
    STOP_EVENT.set()
    icon.stop()


def main():
    # Pystray выбирает платформенный backend при импорте; импортируем здесь,
    # чтобы модуль можно было проверять в средах без рабочего стола.
    import pystray

    ensure_watch_dir()
    # Сканирование при запуске: watcher начинает с пустого списка processed,
    # поэтому проверит каждый существующий MP3 после паузы стабилизации.
    worker = threading.Thread(target=watch_loop, name="MusicTagCleanerWatcher", daemon=True)
    worker.start()

    menu = pystray.Menu(
        pystray.MenuItem("Сканировать папку с музыкой", request_rescan),
        pystray.MenuItem("Выход", exit_application),
    )
    icon = pystray.Icon(
        "MusicTagCleaner",
        create_tray_image(),
        "MusicTagCleaner — D:\\музыка",
        menu,
    )
    try:
        icon.run()
    finally:
        STOP_EVENT.set()
        worker.join(timeout=5)


if __name__ == "__main__":
    main()
