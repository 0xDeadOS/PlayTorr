# Пошаговый план доработки TorrentVideoP

План составлен по результатам полного технического и UX-аудита проекта. Выполнение отмечается чекбоксами по завершении каждого этапа.

## Этап 0. Документирование плана
- [x] Создать файл `docs/IMPLEMENTATION_PLAN.md` со списком задач, затрагиваемых файлов и критериев готовности.

## Этап 1. Безопасность кэша, портативность, логирование и Single-Instance
- [x] **1.1. Безопасная очистка кэша торрентов** (`backend/state_store.py`, `backend/torrent_manager.py`, `app.py`, `desktop/ui_main.py`)
  - [x] Добавить в `StateStore` учёт управляемых путей `managed_downloads` (`register_managed_download`, `get_managed_downloads`, `clear_managed_downloads`, `remove_history_entry`).
  - [x] Регистрировать корневую папку/файл раздачи при получении метаданных торрента.
  - [x] Заменить полное удаление содержимого `download_dir` на `clear_managed_cache(store, tm)`: удалять только зарегистрированные пути, пути из `.fastresume` и служебные `.parts` файлы `libtorrent`, никогда не трогая посторонние файлы пользователя и сам `download_dir`.
  - [x] Считать размер кэша в `SettingsDialog` по тем же управляемым путям и `.parts`.
  - [x] Сбросить `"cleanup_on_exit": false` в dev-конфиге `data/state.json`.
- [x] **1.2. Портативность папок, ротация логов и Single-Instance** (`desktop_app.py`, `build_exe.py`, `TorrentVideoP.spec`)
  - [x] Автопереключение `data_dir` / `download_dir` в `%LOCALAPPDATA%\TorrentVideoP\` при невозможности записи рядом с `.exe`.
  - [x] Заменить `FileHandler` на `RotatingFileHandler` (`2 МБ × 2` бэкапа) и использовать единый поток вместо трёх дескрипторов.
  - [x] Добавить `Single-Instance` через `PySide6.QtNetwork.QLocalServer`/`QLocalSocket` (отключается при `--self-test`), с передачей `target` в уже запущенное окно.
  - [x] Добавить `PySide6.QtNetwork` в `hiddenimports` сборки (`build_exe.py`) и обновить `TorrentVideoP.spec`.

## Этап 2. Торрент-движок, быстрая перемотка, MP4-индекс, Backfill и Seeding
- [x] **2.1. Переиспользование активного торрента и v1/v2 `info_hash`** (`backend/torrent_manager.py`)
  - [x] Поддержать `info_hashes.v2` / `v1` в `libtorrent 2.x`.
  - [x] Не пересоздавать торрент при повторном открытии активного `info_hash` (переиспользовать хэндл и переключать серию через `select_episode`).
  - [x] При переключении на другую раздачу ждать `lt.torrent_removed_alert` (до `1.5 с`), чтобы `.parts` успел закрыться.
  - [x] Увеличить таймаут `_wait_resume_check` до `2.5 с`.
  - [x] Добавить резервные публичные UDP-трекеры для «голых» magnet-ссылок без `&tr=`.
- [x] **2.2. Устранение задержек перемотки** (`backend/torrent_manager.py`, `backend/mp4_index.py`, `desktop/mpv_controller.py`)
  - [x] Перевести лимит RAM-кэша кусков с количества на байты (`PIECE_CACHE_MAX_BYTES = 64 МБ`, минимум 2 куска).
  - [x] Ввести `_stream_generation` для отсечения устаревших HTTP Range-запросов.
  - [x] Отдавать данные из `iter_file_bytes` подчанками по `512 КБ`.
  - [x] Реализовать `backend/mp4_index.py` (построение индекса `время -> байт` по `moov`/`sidx` для `.mp4`, `.m4v`, `.mov`).
  - [x] Запускать `ensure_time_index` автоматически из `_maintenance_loop` сразу по готовности `head` и `tail` кусков + поддерживать `_pending_seek_time`.
  - [x] В `MpvController`: добавить `--sub-auto=fuzzy`, `--demuxer-readahead-secs=20`, `--cache-pause-initial=yes`, `--cache-pause-wait=0.5`; исправить замер `_slow_exact_seek` (мерить только на уже закэшированных участках или локальных файлах); добавить методы `af` нормализации, `screenshot-to-file`, `sub-delay`.
- [x] **2.3. Фильтрация бонусов, Backfill и честное отключение Seeding** (`backend/torrent_manager.py`)
  - [x] Улучшить фильтрацию явных `sample`/`trailer`/`ncop`/`nced` файлов.
  - [x] Назначать приоритет `7` и мягкие дедлайны (`350`/`600 мс`) первым нескачанным кускам `backfill`.
  - [x] При `seeding_enabled = False`: умеренный лимит отдачи (`256 КБ/с`) во время активных загрузок и `set_max_uploads(0)` после завершения загрузок (без паузы хэндла, чтобы `read_piece` продолжал работать).

## Этап 3. Умные функции, настройки и субтитры
- [x] **3.1. `backend/smart_features.py`**
  - [x] Нормализовать `und`, `unk`, `unknown`, `none`, `mul`, `zxx` в `None`.
  - [x] Добавить частичное совпадение названий дорожек по токенам.
  - [x] Удалить неиспользуемую переменную `params` в `lookup_external_skip_segments`.
- [x] **3.2. Настройки, сохранение состояния и гонка субтитров** (`backend/state_store.py`, `desktop/ui_main.py`)
  - [x] Добавить настройки `aniskip_enabled` (выключена по умолчанию), `volume`, `muted`, `window_width`, `window_height`, `window_maximized`.
  - [x] Добавить чекбокс AniSkip в `SettingsDialog`.
  - [x] Защитить `_schedule_torrent_subtitles` проверкой `expected_key == self._source_key` через сигнал Qt в главный поток и чистить старые временные файлы в `_temp_subs_dir`.

## Этап 4. Доведение `mpv_osc.lua` до полного паритета с `OverlayHUD`
- [x] **4.1. UTF-8 ширина текста и ASS-экранирование** (`desktop/mpv_osc.lua`)
  - [x] Реализовать `utf8_len(s)` на Lua 5.1 и заменить байтовую длину `#str` во всех расчётах ширины.
  - [x] Заменить `\239\187\191` в `ass_escape` на `\226\129\160` (`U+2060`).
- [x] **4.2. Полный функционал OSC** (`desktop/mpv_osc.lua`, `desktop/ui_main.py`)
  - [x] Передавать `chapters`, `audio_tracks`, `sub_tracks` и статус просмотра серий (`просмотрено` / `на MM:SS`) в `tvp-state`.
  - [x] Реализовать всплывающие меню (`audio`, `sub`, `speed`, `chapters`) с прокруткой колесом, галочкой активного пункта и кнопкой `«Загрузить файл субтитров…»`.
  - [x] Добавить кнопки `-10` / `+10` и интерактивный слайдер громкости (`0..130%`).
  - [x] Сделать двухслойный Seekbar (прогресс просмотра + отдельная нижняя линия карты торрента), **Precise Seeking** и защиту от сетевого спама `seek` при перетаскивании.
  - [x] Не скрывать панель во время буферизации/`duration <= 0`; динамически менять `sub-pos` (`88 ↔ 98`); развести плашки тостов по ярусам при нехватке ширины; исправить `Hold 2×` на скоростях `>= 2×`; перенаправить `[` / `]` в Python для работы с `AniSkip`.

## Этап 5. Повседневный UX, Drag & Drop, локальные плейлисты и Windows-интеграция
- [x] **5.1. Новые векторные SVG-иконки** (`desktop/icons.py`)
  - [x] Добавить `clipboard`, `camera`, `info`, `pin` (строго без эмодзи в кнопках).
- [x] **5.2. Контекстное меню по ПКМ и функции просмотра** (`desktop/ui_main.py`)
  - [x] ПКМ по видео: Play/Pause, Аудио, Субтитры (со сдвигом `±0.1 с`), Скорость, Выравнивание громкости (`dynaudnorm`), Поверх всех окон, Скриншот (`S`), Информация о медиа и потоке (`I`).
- [x] **5.3. Drag & Drop, буфер обмена, локальные сериалы и хоткеи** (`desktop/ui_main.py`)
  - [x] Drag & Drop для `magnet:`, `.srt/.ass/.ssa/.vtt` поверх видео и папок с сериалами.
  - [x] Автосборка плейлиста из соседних видеофайлов в локальной папке.
  - [x] Кнопка «Вставить» рядом с полем Magnet, `Ctrl+V` на стартовом экране и скачивание `.torrent` по `http(s)://`.
  - [x] Раскладконезависимые горячие клавиши на Windows (`nativeVirtualKey`) для русской раскладки + `F11`, `Alt+Enter`, `J`/`L`, `0–9`, `Z`/`X`, `S`, `I`; умное включение субтитров по `C`.
- [x] **5.4. Стартовый экран, история и Windows sleep block** (`desktop/ui_main.py`)
  - [x] Баннер активной сессии на Главной («Вернуться» / «Остановить»).
  - [x] Управление историей (ПКМ-меню): удалить из истории, удалить с файлами кэша, показать в Проводнике.
  - [x] Живая скорость и пиры при буферизации в середине серии.
  - [x] `SetThreadExecutionState` на Windows против гашения экрана во время воспроизведения.

## Этап 6. Верификация, автотесты и сборка `.exe`
- [x] Заменить `import requests` на `urllib.request` в `tests/verify_desktop.py`.
- [x] Добавить автотесты: безопасная очистка кэша, переиспользование активного торрента, `mp4_index.py` и `norm_lang("und")`, `mpv_osc.lua` с UTF-8, `remove_history_entry` и локальный плейлист папки.
- [x] Обновить `README.md`.
- [x] Запустить `python tests/verify_desktop.py` (все 7 проверок пройдены).
- [x] Пересобрать приложение `python build_exe.py` и повторно проверить `python tests/verify_desktop.py` (включая `--self-test` на `.exe`).
