-- Нативный OSC-интерфейс PlayTorr внутри mpv (ASS / mp.assdraw)
-- Совместим с Lua 5.1 / LuaJIT (без utf8.len и \x-экранирования).
-- Поддерживает: двухслойный seekbar с картой торрента, Precise Seeking,
-- всплывающие меню (Аудио/Субтитры/Скорость/Главы), кнопки ±10с,
-- слайдер громкости, список серий, плашки возобновления/пропуска и обмен с Python.

local mp = require "mp"
local assdraw = require "mp.assdraw"
local utils = require "mp.utils"

local SPEED_LADDER = {0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0}

-- Состояние, получаемое из Python по script-message "tvp-state"
local state = {
    title = "",
    source_kind = "local",
    speed_text = "",
    peers_text = "",
    prog_text = "",
    hw_text = "",
    downloaded_ranges = {},
    episodes = {},
    chapters = {},
    audio_tracks = {},
    sub_tracks = {},
    active_ep_index = -1,
    resume_text = "",
    skip_label = "",
    skip_to = 0,
    next_ep_text = "",
    buffer_text = "",
}

-- Внутреннее состояние mpv и UI
local osd_w, osd_h = 1280, 720
local time_pos = 0
local duration = 0
local paused = false
local volume = 100
local muted = false
local speed = 1.0
local mpv_chapters = {}
local mpv_audio_tracks = {}
local mpv_sub_tracks = {}
local cache_ranges = {}

local show_total_time = false
local visible = true
local last_reported_visible = nil
local last_sub_pos = nil
local hide_timer = nil
local click_timer = nil
local last_mouse_x, last_mouse_y = -1, -1
local mouse_over_ui = false
local drawer_open = false
local drawer_scroll = 0
local open_menu = nil -- "audio" | "sub" | "speed" | "chapters" | nil
local help_open = false
local menu_scroll = 0
local seeking = false
local seek_start_x = 0
local seek_start_y = 0
local seek_start_sec = 0
local seek_preview_sec = 0
local seek_precise_mode = false
local last_preview_seek_time = 0
local vol_dragging = false
local hitboxes = {}

local hold_timer = nil
local hold_active = false
local hold_prev_speed = nil
local hold_target_speed = 2.0
local press_x, press_y = 0, 0
local press_on_video = false

local overlay = mp.create_osd_overlay("ass-events")

-- Цвета в формате ASS BGR (0xBBGGRR)
local COL_WHITE = "FFFFFF"
local COL_TEXT = "F2F4F8"
local COL_MUTED = "B8BFC9"
local COL_DIM = "7A8290"
local COL_BAR_BG = "0D0F14"
local COL_TRACK_BG = "404550"
local COL_TORRENT = "D4B606"     -- бирюзовый (#06b6d4 -> BGR)
local COL_CACHE = "A8AFB8"
local COL_PLAYED = "FFFFFF"
local COL_ACCENT = "E9A50E"      -- #0ea5e9 -> BGR
local COL_ACCENT_SOFT = "F8BD38" -- #38bdf8 -> BGR
local COL_GREEN = "99D334"       -- #34d399 -> BGR

local function scroll_drawer_to_active()
    local eps = state.episodes or {}
    if #eps == 0 then
        drawer_scroll = 0
        return
    end
    local scale = math.max(0.75, math.min(1.4, osd_h / 720))
    local bar_h = math.floor(74 * scale)
    local bar_y = osd_h - bar_h
    local row_h = math.floor(48 * scale)
    local hdr_h = math.floor(34 * scale)
    local max_vis = math.max(4, math.min(10, math.floor((bar_y - 40 - hdr_h) / row_h)))
    local act_pos = 1
    for i, ep in ipairs(eps) do
        if ep.is_active == true then
            act_pos = i
            break
        end
    end
    local max_scroll = math.max(0, #eps - max_vis)
    drawer_scroll = math.max(0, math.min(max_scroll, act_pos - math.ceil(max_vis / 2)))
end

local function ass_escape(s)
    if not s then return "" end
    s = tostring(s)
    -- Word Joiner U+2060 (безопасен в Lua 5.1 / libass)
    s = s:gsub("\\", "\\\226\129\160")
    s = s:gsub("{", "\\{")
    s = s:gsub("}", "\\}")
    s = s:gsub("\r", "")
    s = s:gsub("\n", " ")
    return s
end

local function utf8_chars(s)
    local chars = {}
    for ch in tostring(s or ""):gmatch("[%z\1-\127\194-\244][\128-\191]*") do
        chars[#chars + 1] = ch
    end
    return chars
end

local function utf8_len(s)
    return #utf8_chars(s)
end

local function utf8_truncate(s, max_chars)
    if not s then return "" end
    local chars = utf8_chars(s)
    if #chars <= max_chars then
        return tostring(s)
    end
    local out = {}
    for i = 1, math.max(1, max_chars - 1) do
        out[i] = chars[i]
    end
    return table.concat(out) .. "…"
end

local function text_px(s, font_px)
    return math.floor(utf8_len(s) * font_px * 0.56)
end

local function format_time(sec)
    if not sec or sec ~= sec or sec < 0 then sec = 0 end
    local total = math.floor(sec)
    local h = math.floor(total / 3600)
    local m = math.floor((total % 3600) / 60)
    local s = total % 60
    if h > 0 then
        return string.format("%d:%02d:%02d", h, m, s)
    end
    return string.format("%02d:%02d", m, s)
end

local function send_action(action, arg)
    if arg ~= nil then
        mp.commandv("script-message", "tvp-action", action, tostring(arg))
    else
        mp.commandv("script-message", "tvp-action", action)
    end
end

local function active_chapters()
    if state.chapters and #state.chapters > 0 then
        return state.chapters
    end
    return mpv_chapters or {}
end

local function active_audio_tracks()
    if state.audio_tracks and #state.audio_tracks > 0 then
        return state.audio_tracks
    end
    return mpv_audio_tracks or {}
end

local function active_sub_tracks()
    if state.sub_tracks and #state.sub_tracks > 0 then
        return state.sub_tracks
    end
    return mpv_sub_tracks or {}
end

local function add_hitbox(x, y, w, h, id, data)
    hitboxes[#hitboxes + 1] = {x = x, y = y, w = w, h = h, id = id, data = data}
end

local function hit_test(mx, my)
    for i = #hitboxes, 1, -1 do
        local b = hitboxes[i]
        if mx >= b.x and mx <= b.x + b.w and my >= b.y and my <= b.y + b.h then
            return b
        end
    end
    return nil
end

local function chapter_at(sec)
    local chs = active_chapters()
    if not chs or #chs == 0 then return nil end
    for i = 1, #chs do
        local ch = chs[i]
        local start_t = tonumber(ch.start or ch.time) or 0
        local end_t = tonumber(ch["end"]) or ((chs[i + 1] and tonumber(chs[i + 1].start or chs[i + 1].time)) or duration)
        if sec >= start_t and sec < end_t then
            return ch
        end
    end
    local last = chs[#chs]
    if sec >= (tonumber(last.start or last.time) or 0) then
        return last
    end
    return nil
end

local function is_ratio_buffered(ratio, target_sec)
    if state.source_kind == "local" then
        return true
    end
    if state.downloaded_ranges then
        for _, pair in ipairs(state.downloaded_ranges) do
            if type(pair) == "table" and #pair == 2 then
                local s = tonumber(pair[1]) or 0
                local e = tonumber(pair[2]) or 0
                if ratio >= s - 0.002 and ratio <= e + 0.002 then
                    return true
                end
            end
        end
    end
    if cache_ranges then
        for _, r in ipairs(cache_ranges) do
            local s = tonumber(r.start) or 0
            local e = tonumber(r["end"]) or 0
            if target_sec >= s - 0.5 and target_sec <= e + 0.5 then
                return true
            end
        end
    end
    return false
end

local function sync_sub_pos(vis)
    local target = vis and 88 or 98
    if last_sub_pos ~= target then
        last_sub_pos = target
        pcall(function() mp.set_property_number("sub-pos", target) end)
    end
end

-- Векторные примитивы ASS
local function draw_rect(lines, x, y, w, h, color, alpha)
    if w <= 0 or h <= 0 then return end
    local a = assdraw.ass_new()
    a:draw_start()
    a:rect_cw(x, y, x + w, y + h)
    a:draw_stop()
    lines[#lines + 1] = string.format(
        "{\\pos(0,0)\\an7\\bord0\\shad0\\1c&H%s&\\1a&H%02X&\\p1}%s{\\p0}",
        color, alpha or 0, a.text
    )
end

local function draw_rounded_rect(lines, x, y, w, h, r, color, alpha, border_col, border_alpha, border_w)
    if w <= 0 or h <= 0 then return end
    local rr = math.min(r or 6, w / 2, h / 2)
    local a = assdraw.ass_new()
    a:draw_start()
    a:round_rect_cw(x, y, x + w, y + h, rr)
    a:draw_stop()
    local btag = ""
    if border_col and (border_w or 0) > 0 then
        btag = string.format("\\bord%.1f\\3c&H%s&\\3a&H%02X&", border_w, border_col, border_alpha or 0)
    else
        btag = "\\bord0"
    end
    lines[#lines + 1] = string.format(
        "{\\pos(0,0)\\an7\\shad0%s\\1c&H%s&\\1a&H%02X&\\p1}%s{\\p0}",
        btag, color, alpha or 0, a.text
    )
end

local function draw_text(lines, x, y, text, align, size, color, bold, alpha)
    if not text or text == "" then return end
    local b = bold and 1 or 0
    lines[#lines + 1] = string.format(
        "{\\pos(%.1f,%.1f)\\an%d\\fnSegoe UI\\fs%d\\b%d\\bord0\\shad0\\1c&H%s&\\1a&H%02X&}%s",
        x, y, align or 4, size or 16, b, color or COL_TEXT, alpha or 0, ass_escape(text)
    )
end

local function draw_play_icon(lines, cx, cy, sz, color)
    local a = assdraw.ass_new()
    a:draw_start()
    a:move_to(cx - sz * 0.36, cy - sz * 0.48)
    a:line_to(cx + sz * 0.48, cy)
    a:line_to(cx - sz * 0.36, cy + sz * 0.48)
    a:draw_stop()
    lines[#lines + 1] = string.format("{\\pos(0,0)\\an7\\bord0\\shad0\\1c&H%s&\\p1}%s{\\p0}", color, a.text)
end

local function draw_pause_icon(lines, cx, cy, sz, color)
    local bw = sz * 0.24
    local bh = sz * 0.86
    draw_rect(lines, cx - sz * 0.36, cy - bh / 2, bw, bh, color, 0)
    draw_rect(lines, cx + sz * 0.12, cy - bh / 2, bw, bh, color, 0)
end

local function draw_skip_icon(lines, cx, cy, sz, color, is_next)
    local a = assdraw.ass_new()
    a:draw_start()
    if is_next then
        a:move_to(cx - sz * 0.42, cy - sz * 0.4)
        a:line_to(cx + sz * 0.18, cy)
        a:line_to(cx - sz * 0.42, cy + sz * 0.4)
        a:draw_stop()
        lines[#lines + 1] = string.format("{\\pos(0,0)\\an7\\bord0\\shad0\\1c&H%s&\\p1}%s{\\p0}", color, a.text)
        draw_rect(lines, cx + sz * 0.24, cy - sz * 0.4, sz * 0.16, sz * 0.8, color, 0)
    else
        a:move_to(cx + sz * 0.42, cy - sz * 0.4)
        a:line_to(cx - sz * 0.18, cy)
        a:line_to(cx + sz * 0.42, cy + sz * 0.4)
        a:draw_stop()
        lines[#lines + 1] = string.format("{\\pos(0,0)\\an7\\bord0\\shad0\\1c&H%s&\\p1}%s{\\p0}", color, a.text)
        draw_rect(lines, cx - sz * 0.40, cy - sz * 0.4, sz * 0.16, sz * 0.8, color, 0)
    end
end

local function draw_hamburger(lines, cx, cy, sz, color)
    local w = sz * 0.9
    local h = math.max(1.5, sz * 0.14)
    local gap = sz * 0.30
    draw_rect(lines, cx - w / 2, cy - gap - h / 2, w, h, color, 0)
    draw_rect(lines, cx - w / 2, cy - h / 2, w, h, color, 0)
    draw_rect(lines, cx - w / 2, cy + gap - h / 2, w, h, color, 0)
end

local function draw_back_arrow(lines, cx, cy, sz, color)
    local a = assdraw.ass_new()
    a:draw_start()
    a:move_to(cx + sz * 0.28, cy - sz * 0.42)
    a:line_to(cx - sz * 0.30, cy)
    a:line_to(cx + sz * 0.28, cy + sz * 0.42)
    a:line_to(cx + sz * 0.14, cy + sz * 0.42)
    a:line_to(cx - sz * 0.44, cy)
    a:line_to(cx + sz * 0.14, cy - sz * 0.42)
    a:draw_stop()
    lines[#lines + 1] = string.format("{\\pos(0,0)\\an7\\bord0\\shad0\\1c&H%s&\\p1}%s{\\p0}", color, a.text)
end

local function draw_fs_icon(lines, cx, cy, sz, color)
    local r = sz * 0.42
    local l = sz * 0.28
    local t = math.max(1.6, sz * 0.13)
    draw_rect(lines, cx - r, cy - r, l, t, color, 0)
    draw_rect(lines, cx - r, cy - r, t, l, color, 0)
    draw_rect(lines, cx + r - l, cy - r, l, t, color, 0)
    draw_rect(lines, cx + r - t, cy - r, t, l, color, 0)
    draw_rect(lines, cx - r, cy + r - t, l, t, color, 0)
    draw_rect(lines, cx - r, cy + r - l, t, l, color, 0)
    draw_rect(lines, cx + r - l, cy + r - t, l, t, color, 0)
    draw_rect(lines, cx + r - t, cy + r - l, t, l, color, 0)
end

local function draw_speaker(lines, cx, cy, sz, color, is_muted)
    local a = assdraw.ass_new()
    a:draw_start()
    a:move_to(cx - sz * 0.42, cy - sz * 0.18)
    a:line_to(cx - sz * 0.16, cy - sz * 0.18)
    a:line_to(cx + sz * 0.14, cy - sz * 0.46)
    a:line_to(cx + sz * 0.14, cy + sz * 0.46)
    a:line_to(cx - sz * 0.16, cy + sz * 0.18)
    a:line_to(cx - sz * 0.42, cy + sz * 0.18)
    a:draw_stop()
    lines[#lines + 1] = string.format("{\\pos(0,0)\\an7\\bord0\\shad0\\1c&H%s&\\p1}%s{\\p0}", color, a.text)
    if is_muted then
        local t = math.max(1.5, sz * 0.12)
        draw_rect(lines, cx + sz * 0.24, cy - sz * 0.06, sz * 0.24, t, "7B7BFF", 0)
    else
        draw_rect(lines, cx + sz * 0.26, cy - sz * 0.20, math.max(1.4, sz * 0.10), sz * 0.40, color, 0)
        draw_rect(lines, cx + sz * 0.42, cy - sz * 0.34, math.max(1.4, sz * 0.10), sz * 0.68, color, 0)
    end
end

local function track_stats(list)
    local total = #list
    local sel_idx = 0
    for i, tr in ipairs(list) do
        if tr.selected then
            sel_idx = i
            break
        end
    end
    return sel_idx, total
end

local function cycle_track(kind, delta)
    local prop = kind == "audio" and "aid" or "sid"
    local list = kind == "audio" and active_audio_tracks() or active_sub_tracks()
    if #list == 0 then
        mp.osd_message(kind == "audio" and "Аудиодорожек нет" or "Субтитров нет", 1.2)
        return
    end
    local sel_idx = track_stats(list)
    local target = sel_idx + delta
    if kind == "sub" and delta < 0 then
        mp.set_property(prop, "no")
        mp.osd_message("Субтитры выключены", 1.2)
        send_action("sub-changed", "no")
        return
    end
    if target > #list then
        if kind == "sub" then
            mp.set_property(prop, "no")
            mp.osd_message("Субтитры выключены", 1.2)
            send_action("sub-changed", "no")
            return
        end
        target = 1
    elseif target < 1 then
        target = #list
    end
    local tr = list[target]
    mp.set_property_number(prop, tr.id)
    local lbl = tr.label or tr.title or tr.lang or ("#" .. tostring(target))
    local prefix = kind == "audio" and "Аудио: " or "Субтитры: "
    mp.osd_message(prefix .. tostring(lbl), 1.5)
    send_action(kind == "audio" and "audio-changed" or "sub-changed", tr.id)
end

local function next_speed_rung(cur, delta)
    local idx = 4
    local best = 999
    for i, v in ipairs(SPEED_LADDER) do
        local d = math.abs(v - cur)
        if d < best then
            best = d
            idx = i
        end
    end
    local nidx = math.max(1, math.min(#SPEED_LADDER, idx + delta))
    return SPEED_LADDER[nidx]
end

local function step_speed(delta)
    local nxt = next_speed_rung(speed or 1.0, delta)
    mp.set_property_number("speed", nxt)
    mp.osd_message(string.format("Скорость: %g×", nxt), 1.2)
end

local function build_menu_items(kind)
    local items = {}
    if kind == "audio" then
        for _, tr in ipairs(active_audio_tracks()) do
            items[#items + 1] = {
                label = tr.label or tr.title or tr.lang or ("Дорожка #" .. tostring(tr.id)),
                selected = tr.selected == true,
                action = "pick-audio-id",
                arg = tr.id,
            }
        end
        if #items == 0 then
            items[#items + 1] = {label = "Аудиодорожек нет", selected = false, disabled = true}
        end
        return "Аудиодорожки", items, nil
    elseif kind == "sub" then
        local list = active_sub_tracks()
        local any_sel = false
        for _, tr in ipairs(list) do
            if tr.selected then any_sel = true; break end
        end
        items[#items + 1] = {
            label = "Выключены",
            selected = not any_sel,
            action = "pick-sub-id",
            arg = "no",
        }
        for _, tr in ipairs(list) do
            items[#items + 1] = {
                label = tr.label or tr.title or tr.lang or ("Субтитры #" .. tostring(tr.id)),
                selected = tr.selected == true,
                action = "pick-sub-id",
                arg = tr.id,
            }
        end
        return "Субтитры", items, {label = "Загрузить файл субтитров…", action = "pick-sub"}
    elseif kind == "speed" then
        for _, spd in ipairs(SPEED_LADDER) do
            items[#items + 1] = {
                label = string.format("%g×", spd),
                selected = math.abs((speed or 1.0) - spd) < 0.01,
                action = "pick-speed",
                arg = spd,
            }
        end
        return "Скорость воспроизведения", items, nil
    elseif kind == "chapters" then
        local chs = active_chapters()
        local cur_ch = chapter_at(time_pos)
        for i, ch in ipairs(chs) do
            local st = tonumber(ch.start or ch.time) or 0
            local ttl = ch.title or ("Сегмент " .. tostring(i))
            if ttl == "(unnamed)" or ttl == "" then ttl = "Сегмент " .. tostring(i) end
            items[#items + 1] = {
                label = string.format("%s  (%s)", ttl, format_time(st)),
                selected = (cur_ch == ch),
                action = "seek",
                arg = string.format("%.2f", st),
            }
        end
        if #items == 0 then
            items[#items + 1] = {label = "Глав нет", selected = false, disabled = true}
        end
        return "Главы", items, nil
    end
    return "", {}, nil
end

local function is_buffering_or_loading()
    return (duration <= 0) or (state.buffer_text ~= nil and state.buffer_text ~= "")
end

-- Основная отрисовка
local function render()
    if osd_w <= 0 or osd_h <= 0 then
        overlay.data = ""
        overlay:update()
        return
    end

    overlay.res_x = osd_w
    overlay.res_y = osd_h
    hitboxes = {}
    local lines = {}
    local scale = math.max(0.75, math.min(1.4, osd_h / 720))
    local fs_main = math.floor(16 * scale)
    local fs_small = math.floor(13 * scale)
    local fs_title = math.floor(15 * scale)

    local mx, my = last_mouse_x, last_mouse_y
    local top_h = math.floor(32 * scale)
    local bot_h = math.floor(42 * scale)
    local bar_h = top_h + bot_h
    local bar_y = osd_h - bar_h
    local top_y = bar_y
    local bot_y = bar_y + top_h
    local pad_x = math.floor(14 * scale)

    -- 1. Центральная плашка буферизации (всегда видна, если есть текст)
    if state.buffer_text and state.buffer_text ~= "" then
        local shown_buf = utf8_truncate(state.buffer_text, 72)
        local bw = math.min(osd_w - 64, math.max(math.floor(240 * scale), text_px(shown_buf, fs_main) + math.floor(46 * scale)))
        local bh = math.floor(44 * scale)
        local bx = (osd_w - bw) / 2
        local by = (osd_h - bh) / 2
        draw_rounded_rect(lines, bx, by, bw, bh, 10, COL_BAR_BG, 35, COL_WHITE, 205, 1)
        draw_text(lines, osd_w / 2, by + bh / 2, shown_buf, 5, fs_main, COL_TEXT, true, 0)
    end

    -- 2. Индикатор удержания ускорения
    if hold_active then
        local txt = string.format("%g×", hold_target_speed)
        local bw, bh = math.floor(78 * scale), math.floor(32 * scale)
        local bx, by = (osd_w - bw) / 2, math.floor(20 * scale)
        draw_rounded_rect(lines, bx, by, bw, bh, 10, COL_BAR_BG, 35, COL_ACCENT_SOFT, 100, 1.2)
        draw_text(lines, bx + bw / 2, by + bh / 2, txt, 5, fs_main, COL_ACCENT_SOFT, true, 0)
    end

    -- 3. Основной нижний бар
    if visible then
        draw_rect(lines, 0, top_y, osd_w, top_h, COL_BAR_BG, 68)
        draw_rect(lines, 0, bot_y, osd_w, bot_h, COL_BAR_BG, 48)
        draw_rect(lines, 0, top_y, osd_w, 1, COL_WHITE, 225)

        -- === ВЕРХНЯЯ СТРОКА ===
        local lx = pad_x
        local tcy = top_y + top_h / 2

        -- Кнопка «Главная»
        local btn_home_w = math.floor(28 * scale)
        local h_home = (mx >= lx and mx <= lx + btn_home_w and my >= top_y and my <= top_y + top_h)
        if h_home then draw_rounded_rect(lines, lx, top_y + 3, btn_home_w, top_h - 6, 5, COL_WHITE, 220) end
        draw_back_arrow(lines, lx + btn_home_w / 2, tcy, 14 * scale, h_home and COL_WHITE or COL_TEXT)
        add_hitbox(lx, top_y, btn_home_w, top_h, "go-home")
        lx = lx + btn_home_w + math.floor(4 * scale)

        -- Кнопка списка серий (≡)
        local ep_count = #(state.episodes or {})
        if ep_count > 0 then
            local btn_ep_w = math.floor(28 * scale)
            local h_ep = drawer_open or (mx >= lx and mx <= lx + btn_ep_w and my >= top_y and my <= top_y + top_h)
            if h_ep then
                draw_rounded_rect(
                    lines, lx, top_y + 3, btn_ep_w, top_h - 6, 5,
                    drawer_open and COL_ACCENT or COL_WHITE,
                    drawer_open and 170 or 220
                )
            end
            draw_hamburger(lines, lx + btn_ep_w / 2, tcy, 14 * scale, drawer_open and COL_ACCENT_SOFT or COL_TEXT)
            add_hitbox(lx, top_y, btn_ep_w, top_h, "toggle-drawer")
            lx = lx + btn_ep_w + math.floor(4 * scale)
        end

        -- Кнопки глав
        local chs = active_chapters()
        if #chs > 1 then
            local cw = math.floor(22 * scale)
            local h_pc = (mx >= lx and mx <= lx + cw and my >= top_y and my <= top_y + top_h)
            if h_pc then draw_rounded_rect(lines, lx, top_y + 4, cw, top_h - 8, 4, COL_WHITE, 225) end
            draw_text(lines, lx + cw / 2, tcy, "◄", 5, fs_small, h_pc and COL_WHITE or COL_MUTED, false, 0)
            add_hitbox(lx, top_y, cw, top_h, "prev-chapter")
            lx = lx + cw
            local h_nc = (mx >= lx and mx <= lx + cw and my >= top_y and my <= top_y + top_h)
            if h_nc then draw_rounded_rect(lines, lx, top_y + 4, cw, top_h - 8, 4, COL_WHITE, 225) end
            draw_text(lines, lx + cw / 2, tcy, "►", 5, fs_small, h_nc and COL_WHITE or COL_MUTED, false, 0)
            add_hitbox(lx, top_y, cw, top_h, "next-chapter")
            lx = lx + cw + math.floor(6 * scale)
        end

        -- Правая часть верхней строки: Настройки + статистика торрента
        local rx = osd_w - pad_x
        local set_w = math.floor(84 * scale)
        local h_set = (mx >= rx - set_w and mx <= rx and my >= top_y and my <= top_y + top_h)
        if h_set then draw_rounded_rect(lines, rx - set_w, top_y + 4, set_w, top_h - 8, 5, COL_WHITE, 220) end
        draw_text(lines, rx - set_w / 2, tcy, "Настройки", 5, fs_small, h_set and COL_WHITE or COL_MUTED, false, 0)
        add_hitbox(rx - set_w, top_y, set_w, top_h, "open-settings")
        rx = rx - set_w - math.floor(10 * scale)

        if state.source_kind == "torrent" then
            local parts = {}
            if state.speed_text and state.speed_text ~= "" then parts[#parts + 1] = state.speed_text end
            if state.peers_text and state.peers_text ~= "" and osd_w >= 880 then parts[#parts + 1] = state.peers_text end
            if state.prog_text and state.prog_text ~= "" then parts[#parts + 1] = state.prog_text end
            if state.hw_text and state.hw_text ~= "" and osd_w > 1100 then parts[#parts + 1] = state.hw_text end
            local stat_str = table.concat(parts, "  •  ")
            if stat_str ~= "" then
                local est_w = math.min(math.floor(osd_w * 0.44), text_px(stat_str, fs_small) + math.floor(12 * scale))
                draw_text(lines, rx, tcy, stat_str, 6, fs_small, COL_ACCENT_SOFT, false, 15)
                rx = rx - est_w - math.floor(14 * scale)
            end
        elseif state.hw_text and state.hw_text ~= "" and osd_w >= 860 then
            draw_text(lines, rx, tcy, state.hw_text, 6, fs_small, COL_DIM, false, 0)
            rx = rx - text_px(state.hw_text, fs_small) - math.floor(16 * scale)
        end

        -- Название видео
        local avail_title_px = math.max(80, rx - lx - 12)
        local max_chars = math.max(14, math.floor(avail_title_px / (fs_title * 0.54)))
        local title_txt = utf8_truncate(state.title ~= "" and state.title or "TorrentVideoP", max_chars)
        draw_text(lines, lx + 4, tcy, title_txt, 4, fs_title, COL_TEXT, false, 0)

        -- === НИЖНЯЯ СТРОКА ===
        local bx = pad_x
        local bcy = bot_y + bot_h / 2

        -- Play / Pause
        local play_w = math.floor(30 * scale)
        local h_play = (mx >= bx and mx <= bx + play_w and my >= bot_y and my <= bot_y + bot_h)
        if h_play then draw_rounded_rect(lines, bx, bot_y + 4, play_w, bot_h - 8, 6, COL_WHITE, 225) end
        if paused then
            draw_play_icon(lines, bx + play_w / 2, bcy, 17 * scale, h_play and COL_ACCENT_SOFT or COL_WHITE)
        else
            draw_pause_icon(lines, bx + play_w / 2, bcy, 17 * scale, h_play and COL_ACCENT_SOFT or COL_WHITE)
        end
        add_hitbox(bx, bot_y, play_w, bot_h, "toggle-pause")
        bx = bx + play_w + math.floor(3 * scale)

        -- Prev / Next серия
        if ep_count > 1 then
            local sw = math.floor(24 * scale)
            local can_prev = state.active_ep_index > 0
            local can_next = state.active_ep_index >= 0 and state.active_ep_index + 1 < ep_count
            draw_skip_icon(lines, bx + sw / 2, bcy, 14 * scale, can_prev and COL_TEXT or COL_DIM, false)
            if can_prev then add_hitbox(bx, bot_y, sw, bot_h, "prev-ep") end
            bx = bx + sw
            draw_skip_icon(lines, bx + sw / 2, bcy, 14 * scale, can_next and COL_TEXT or COL_DIM, true)
            if can_next then add_hitbox(bx, bot_y, sw, bot_h, "next-ep") end
            bx = bx + sw + math.floor(4 * scale)
        end

        -- Кнопки -10с / +10с (на окнах шире 900 px)
        if osd_w >= 900 then
            local jw = math.floor(32 * scale)
            local h_b10 = (mx >= bx and mx <= bx + jw and my >= bot_y and my <= bot_y + bot_h)
            if h_b10 then draw_rounded_rect(lines, bx, bot_y + 6, jw, bot_h - 12, 5, COL_WHITE, 225) end
            draw_text(lines, bx + jw / 2, bcy, "-10", 5, fs_small, h_b10 and COL_WHITE or COL_MUTED, false, 0)
            add_hitbox(bx, bot_y, jw, bot_h, "seek-back10")
            bx = bx + jw + 2
            local h_f10 = (mx >= bx and mx <= bx + jw and my >= bot_y and my <= bot_y + bot_h)
            if h_f10 then draw_rounded_rect(lines, bx, bot_y + 6, jw, bot_h - 12, 5, COL_WHITE, 225) end
            draw_text(lines, bx + jw / 2, bcy, "+10", 5, fs_small, h_f10 and COL_WHITE or COL_MUTED, false, 0)
            add_hitbox(bx, bot_y, jw, bot_h, "seek-fwd10")
            bx = bx + jw + math.floor(6 * scale)
        end

        -- Текущее время
        local shown_pos = seeking and seek_preview_sec or time_pos
        local pos_w = math.floor((duration >= 3600 and 70 or 54) * scale)
        draw_text(lines, bx + pos_w / 2, bcy, format_time(shown_pos), 5, fs_main, COL_TEXT, false, 0)
        bx = bx + pos_w + math.floor(8 * scale)

        -- Правый блок нижней строки
        local brx = osd_w - pad_x

        -- Fullscreen
        local fs_w = math.floor(28 * scale)
        local h_fs = (mx >= brx - fs_w and mx <= brx and my >= bot_y and my <= bot_y + bot_h)
        if h_fs then draw_rounded_rect(lines, brx - fs_w, bot_y + 4, fs_w, bot_h - 8, 6, COL_WHITE, 225) end
        draw_fs_icon(lines, brx - fs_w / 2, bcy, 15 * scale, h_fs and COL_ACCENT_SOFT or COL_TEXT)
        add_hitbox(brx - fs_w, bot_y, fs_w, bot_h, "toggle-fullscreen")
        brx = brx - fs_w - math.floor(6 * scale)

        -- Громкость (текст + слайдер + иконка динамика)
        local vol_pct_w = math.floor(38 * scale)
        local vol_str = muted and "0%" or string.format("%d%%", math.floor(volume + 0.5))
        draw_text(lines, brx - 2, bcy, vol_str, 6, fs_small, (muted or volume <= 0) and COL_DIM or COL_MUTED, false, 0)
        brx = brx - vol_pct_w

        if osd_w >= 940 then
            local vs_w = math.floor(64 * scale)
            local vs_x = brx - vs_w
            local vs_h = math.max(4, math.floor(5 * scale))
            local vs_y = bcy - vs_h / 2
            local vol_ratio = muted and 0 or math.max(0, math.min(1, volume / 130))
            draw_rounded_rect(lines, vs_x, vs_y, vs_w, vs_h, 2, COL_TRACK_BG, 90)
            if vol_ratio > 0 then
                draw_rounded_rect(lines, vs_x, vs_y, vol_ratio * vs_w, vs_h, 2, COL_ACCENT_SOFT, 0)
            end
            local k_x = vs_x + vol_ratio * vs_w
            draw_rounded_rect(lines, k_x - 3, bcy - 5, 6, 10, 3, COL_WHITE, 0)
            add_hitbox(vs_x - 3, bot_y, vs_w + 6, bot_h, "vol-slider", {x = vs_x, w = vs_w})
            brx = vs_x - math.floor(4 * scale)
        end

        local mute_w = math.floor(26 * scale)
        local h_vol = (mx >= brx - mute_w and mx <= brx and my >= bot_y and my <= bot_y + bot_h)
        if h_vol then draw_rounded_rect(lines, brx - mute_w, bot_y + 5, mute_w, bot_h - 10, 5, COL_WHITE, 225) end
        draw_speaker(lines, brx - mute_w / 2, bcy, 15 * scale, (muted or volume <= 0) and COL_DIM or COL_TEXT, muted or volume <= 0)
        add_hitbox(brx - mute_w, bot_y, mute_w, bot_h, "toggle-mute")
        brx = brx - mute_w - math.floor(6 * scale)

        -- Скорость
        local spd_w = math.floor(46 * scale)
        local spd_active = (open_menu == "speed") or (math.abs(speed - 1.0) > 0.01)
        local h_spd = (open_menu == "speed") or (mx >= brx - spd_w and mx <= brx and my >= bot_y and my <= bot_y + bot_h)
        if h_spd then
            draw_rounded_rect(
                lines, brx - spd_w, bot_y + 5, spd_w, bot_h - 10, 6,
                open_menu == "speed" and COL_ACCENT or COL_WHITE,
                open_menu == "speed" and 170 or 225
            )
        end
        draw_text(lines, brx - spd_w / 2, bcy, string.format("%g×", speed), 5, fs_small, spd_active and COL_ACCENT_SOFT or COL_TEXT, true, 0)
        add_hitbox(brx - spd_w, bot_y, spd_w, bot_h, "menu-speed")
        brx = brx - spd_w - math.floor(4 * scale)

        -- Субтитры
        local s_sel, s_tot = track_stats(active_sub_tracks())
        local sub_w = math.floor(54 * scale)
        local h_sub = (open_menu == "sub") or (mx >= brx - sub_w and mx <= brx and my >= bot_y and my <= bot_y + bot_h)
        if h_sub then
            draw_rounded_rect(
                lines, brx - sub_w, bot_y + 5, sub_w, bot_h - 10, 6,
                open_menu == "sub" and COL_ACCENT or COL_WHITE,
                open_menu == "sub" and 170 or 225
            )
        end
        local sub_lbl = (s_tot > 0) and string.format("S %d/%d", s_sel, s_tot) or "S -"
        draw_text(lines, brx - sub_w / 2, bcy, sub_lbl, 5, fs_small, (s_sel > 0 or open_menu == "sub") and COL_ACCENT_SOFT or COL_MUTED, s_sel > 0, 0)
        add_hitbox(brx - sub_w, bot_y, sub_w, bot_h, "menu-sub")
        brx = brx - sub_w - math.floor(4 * scale)

        -- Аудио
        local a_sel, a_tot = track_stats(active_audio_tracks())
        local aud_w = math.floor(54 * scale)
        local h_aud = (open_menu == "audio") or (mx >= brx - aud_w and mx <= brx and my >= bot_y and my <= bot_y + bot_h)
        if h_aud then
            draw_rounded_rect(
                lines, brx - aud_w, bot_y + 5, aud_w, bot_h - 10, 6,
                open_menu == "audio" and COL_ACCENT or COL_WHITE,
                open_menu == "audio" and 170 or 225
            )
        end
        local aud_lbl = (a_tot > 0) and string.format("A %d/%d", a_sel, a_tot) or "A -"
        draw_text(lines, brx - aud_w / 2, bcy, aud_lbl, 5, fs_small, (open_menu == "audio") and COL_ACCENT_SOFT or ((a_tot > 0) and COL_TEXT or COL_DIM), open_menu == "audio", 0)
        add_hitbox(brx - aud_w, bot_y, aud_w, bot_h, "menu-audio")
        brx = brx - aud_w - math.floor(4 * scale)

        -- Главы (кнопка меню, если есть главы)
        if #chs > 0 and osd_w >= 840 then
            local ch_w = math.floor(46 * scale)
            local h_ch = (open_menu == "chapters") or (mx >= brx - ch_w and mx <= brx and my >= bot_y and my <= bot_y + bot_h)
            if h_ch then
                draw_rounded_rect(
                    lines, brx - ch_w, bot_y + 5, ch_w, bot_h - 10, 6,
                    open_menu == "chapters" and COL_ACCENT or COL_WHITE,
                    open_menu == "chapters" and 170 or 225
                )
            end
            draw_text(lines, brx - ch_w / 2, bcy, "Главы", 5, math.floor(11 * scale), open_menu == "chapters" and COL_ACCENT_SOFT or COL_MUTED, open_menu == "chapters", 0)
            add_hitbox(brx - ch_w, bot_y, ch_w, bot_h, "menu-chapters")
            brx = brx - ch_w - math.floor(4 * scale)
        end

        -- Оставшееся / общее время
        local rem_w = math.floor((duration >= 3600 and 78 or 60) * scale)
        local rem_txt = show_total_time and format_time(duration) or ("-" .. format_time(math.max(0, duration - shown_pos)))
        draw_text(lines, brx - rem_w / 2, bcy, rem_txt, 5, fs_main, COL_TEXT, false, 0)
        add_hitbox(brx - rem_w, bot_y, rem_w, bot_h, "toggle-time-mode")
        brx = brx - rem_w - math.floor(8 * scale)

        -- === ДВУХСЛОЙНЫЙ SEEKBAR С НЕПЕРЕКРЫВАЕМОЙ КАРТОЙ КУСКОВ ТОРРЕНТА ===
        local sb_x = bx
        local sb_w = math.max(60, brx - bx)
        local sb_h = math.floor(18 * scale)
        local sb_y = bcy - sb_h / 2
        local map_h = math.max(3, math.floor(4 * scale))
        local prog_h = math.max(6, sb_h - map_h - 1)
        local map_y = sb_y + prog_h + 1
        local sb_hit = (mx >= sb_x and mx <= sb_x + sb_w and my >= bot_y and my <= bot_y + bot_h)

        -- Базовый трек прогресса
        draw_rect(lines, sb_x, sb_y, sb_w, prog_h, COL_TRACK_BG, 145)
        -- Базовый трек карты загрузки
        draw_rect(lines, sb_x, map_y, sb_w, map_h, COL_TRACK_BG, 165)

        -- Слой карты загрузки торрента (всегда виден снизу, не затирается белой полосой!)
        if state.downloaded_ranges and #state.downloaded_ranges > 0 then
            for _, pair in ipairs(state.downloaded_ranges) do
                if type(pair) == "table" and #pair == 2 then
                    local s = math.max(0, math.min(1, tonumber(pair[1]) or 0))
                    local e = math.max(s, math.min(1, tonumber(pair[2]) or 0))
                    local rx = sb_x + s * sb_w
                    local rw = math.max(2, (e - s) * sb_w)
                    draw_rect(lines, rx, map_y, rw, map_h, COL_TORRENT, 20)
                end
            end
        end

        -- Слой RAM-кэша mpv
        if duration > 0 and cache_ranges and #cache_ranges > 0 then
            for _, r in ipairs(cache_ranges) do
                local s = math.max(0, math.min(1, (tonumber(r.start) or 0) / duration))
                local e = math.max(s, math.min(1, (tonumber(r["end"]) or 0) / duration))
                local rx = sb_x + s * sb_w
                local rw = math.max(2, (e - s) * sb_w)
                draw_rect(lines, rx, sb_y, rw, prog_h, COL_CACHE, 150)
            end
        end

        -- Просмотренная часть + белый ползунок
        local pos_ratio = (duration > 0) and math.max(0, math.min(1, shown_pos / duration)) or 0
        if pos_ratio > 0 then
            draw_rect(lines, sb_x, sb_y, pos_ratio * sb_w, prog_h, COL_PLAYED, 0)
        end
        local knob_w = math.max(3, math.floor(4 * scale))
        local knob_x = math.max(sb_x, math.min(sb_x + sb_w - knob_w, sb_x + pos_ratio * sb_w - knob_w / 2))
        draw_rect(lines, knob_x, sb_y - 2, knob_w, sb_h + 4, COL_WHITE, 0)

        -- Засечки глав (включая AniSkip)
        if duration > 0 and #chs > 1 then
            for i = 2, #chs do
                local ct = tonumber(chs[i].start or chs[i].time) or 0
                if ct > 0 and ct < duration then
                    local cx = sb_x + (ct / duration) * sb_w
                    draw_rect(lines, cx, sb_y, 2, prog_h, COL_BAR_BG, 40)
                end
            end
        end

        add_hitbox(sb_x, bot_y, sb_w, bot_h, "seekbar", {x = sb_x, w = sb_w})

        -- Тултип времени, главы и режима точной подводки
        if (sb_hit or seeking) and duration > 0 then
            local ratio = math.max(0, math.min(1, (mx - sb_x) / sb_w))
            local hover_t = seeking and seek_preview_sec or (ratio * duration)
            local now_hover = mp.get_time()
            local hover_bucket = math.floor(hover_t)
            if (not _tvp_hover_active) or (_tvp_last_hover_bucket ~= hover_bucket) or (now_hover - (_tvp_last_hover_ts or 0) >= 0.12) then
                _tvp_hover_active = true
                _tvp_last_hover_bucket = hover_bucket
                _tvp_last_hover_ts = now_hover
                mp.commandv("script-message", "tvp-action", "seek-hover", string.format("%.2f", hover_t), string.format("%.4f", ratio))
            end
            local ch = chapter_at(hover_t)
            local tip = format_time(hover_t)
            if ch and ch.title and ch.title ~= "" and ch.title ~= "(unnamed)" then
                tip = utf8_truncate(ch.title, 34) .. "  •  " .. tip
            end
            if seeking and seek_precise_mode then
                tip = tip .. "  •  точная подводка"
            end
            local tip_w = math.max(math.floor(68 * scale), text_px(tip, fs_small) + math.floor(24 * scale))
            local tip_h = math.floor(26 * scale)
            local tx = math.max(8, math.min(osd_w - tip_w - 8, mx - tip_w / 2))
            local ty = bar_y - tip_h - math.floor(8 * scale)
            draw_rounded_rect(lines, tx, ty, tip_w, tip_h, 6, COL_BAR_BG, 30, COL_WHITE, 200, 1)
            draw_text(lines, tx + tip_w / 2, ty + tip_h / 2, tip, 5, fs_small, COL_TEXT, true, 0)
            draw_rect(lines, sb_x + (seeking and pos_ratio or ratio) * sb_w, sb_y, 1.5, prog_h, COL_WHITE, 110)
        elseif _tvp_hover_active then
            _tvp_hover_active = false
            _tvp_last_hover_bucket = nil
            mp.commandv("script-message", "tvp-action", "seek-hover-end")
        end
    end

    -- 4. Всплывающее меню (Аудио / Субтитры / Скорость / Главы)
    local right_panel_left = osd_w - pad_x
    if visible and open_menu then
        local m_title, m_items, m_footer = build_menu_items(open_menu)
        local mw = math.min(math.floor(330 * scale), math.floor(osd_w * 0.44))
        local row_h = math.floor(32 * scale)
        local hdr_h = math.floor(32 * scale)
        local ftr_h = m_footer and math.floor(38 * scale) or 0
        local max_vis = math.max(4, math.min(10, math.floor((bar_y - 40 - hdr_h - ftr_h) / row_h)))
        local max_scroll = math.max(0, #m_items - max_vis)
        menu_scroll = math.max(0, math.min(max_scroll, menu_scroll))
        local shown_rows = math.min(max_vis, #m_items)
        local mh = hdr_h + shown_rows * row_h + ftr_h + 10
        local mx_box = osd_w - pad_x - mw
        local my_box = bar_y - mh - math.floor(10 * scale)
        right_panel_left = math.min(right_panel_left, mx_box - math.floor(10 * scale))

        draw_rounded_rect(lines, mx_box, my_box, mw, mh, 10, COL_BAR_BG, 20, COL_WHITE, 200, 1)
        add_hitbox(mx_box, my_box, mw, mh, "menu-bg")
        draw_text(lines, mx_box + 12, my_box + hdr_h / 2, m_title, 4, fs_small, COL_TEXT, true, 0)
        local close_w = math.floor(28 * scale)
        local cx = mx_box + mw - close_w
        draw_text(lines, cx + close_w / 2, my_box + hdr_h / 2, "×", 5, fs_main, COL_MUTED, false, 0)
        add_hitbox(cx, my_box, close_w, hdr_h, "close-menu")

        local label_max = math.max(18, math.floor((mw - 38) / (fs_small * 0.56)))
        for i = 1, shown_rows do
            local item = m_items[menu_scroll + i]
            if item then
                local ry = my_box + hdr_h + (i - 1) * row_h
                local is_hov = (not item.disabled) and (mx >= mx_box + 6 and mx <= mx_box + mw - 6 and my >= ry and my <= ry + row_h - 3)
                if item.selected then
                    draw_rounded_rect(lines, mx_box + 6, ry + 1, mw - 12, row_h - 4, 6, COL_ACCENT, 175, COL_ACCENT_SOFT, 100, 1)
                elseif is_hov then
                    draw_rounded_rect(lines, mx_box + 6, ry + 1, mw - 12, row_h - 4, 6, COL_WHITE, 222)
                end
                local prefix = item.selected and "✓  " or "    "
                local txt_col = item.disabled and COL_DIM or (item.selected and COL_WHITE or COL_TEXT)
                draw_text(
                    lines, mx_box + 12, ry + row_h / 2 - 1,
                    prefix .. utf8_truncate(item.label, label_max),
                    4, fs_small, txt_col, item.selected, 0
                )
                if not item.disabled and item.action then
                    add_hitbox(mx_box + 6, ry, mw - 12, row_h - 3, "menu-item", {action = item.action, arg = item.arg})
                end
            end
        end

        if m_footer then
            local fy = my_box + hdr_h + shown_rows * row_h + 4
            local fh = ftr_h - 8
            local h_f = (mx >= mx_box + 8 and mx <= mx_box + mw - 8 and my >= fy and my <= fy + fh)
            draw_rounded_rect(lines, mx_box + 8, fy, mw - 16, fh, 6, COL_WHITE, h_f and 205 or 225, COL_WHITE, 185, 1)
            draw_text(lines, mx_box + mw / 2, fy + fh / 2, m_footer.label, 5, fs_small, COL_TEXT, true, 0)
            add_hitbox(mx_box + 8, fy, mw - 16, fh, "menu-item", {action = m_footer.action})
        end
    end

    -- 5. Выдвижная панель серий справа над баром
    if drawer_open and #(state.episodes or {}) > 0 then
        local dw = math.min(math.floor(340 * scale), math.floor(osd_w * 0.42))
        local row_h = math.floor(48 * scale)
        local hdr_h = math.floor(34 * scale)
        local max_vis = math.max(4, math.min(10, math.floor((bar_y - 40 - hdr_h) / row_h)))
        local max_scroll = math.max(0, #state.episodes - max_vis)
        drawer_scroll = math.max(0, math.min(max_scroll, drawer_scroll))
        local shown_rows = math.min(max_vis, #state.episodes)
        local dh = hdr_h + shown_rows * row_h + 10
        local dx = osd_w - pad_x - dw
        local dy = bar_y - dh - math.floor(10 * scale)
        right_panel_left = math.min(right_panel_left, dx - math.floor(10 * scale))

        draw_rounded_rect(lines, dx, dy, dw, dh, 10, COL_BAR_BG, 22, COL_WHITE, 205, 1)
        add_hitbox(dx, dy, dw, dh, "drawer-bg")
        local hdr_title = "Серии раздачи"
        if #state.episodes > max_vis then
            hdr_title = string.format(
                "Серии (%d–%d из %d)",
                drawer_scroll + 1,
                math.min(#state.episodes, drawer_scroll + shown_rows),
                #state.episodes
            )
        end
        draw_text(lines, dx + 12, dy + hdr_h / 2, hdr_title, 4, fs_main, COL_TEXT, true, 0)
        local close_w = math.floor(32 * scale)
        local cx = dx + dw - close_w
        local h_close = (mx >= cx and mx <= dx + dw and my >= dy and my <= dy + hdr_h)
        if h_close then
            draw_rounded_rect(lines, cx + 2, dy + 4, close_w - 6, hdr_h - 8, 6, COL_WHITE, 210)
        end
        draw_text(lines, cx + close_w / 2 - 1, dy + hdr_h / 2, "×", 5, fs_main, h_close and COL_WHITE or COL_MUTED, false, 0)
        add_hitbox(cx, dy, close_w, hdr_h, "close-drawer")

        if #state.episodes > max_vis then
            local step = math.max(1, max_vis - 1)
            local nav_w = math.floor(24 * scale)
            local down_x = cx - nav_w - 2
            local up_x = down_x - nav_w - 2
            local can_up = drawer_scroll > 0
            local can_down = drawer_scroll < max_scroll
            local h_up = can_up and (mx >= up_x and mx <= up_x + nav_w and my >= dy and my <= dy + hdr_h)
            local h_dn = can_down and (mx >= down_x and mx <= down_x + nav_w and my >= dy and my <= dy + hdr_h)
            if h_up then draw_rounded_rect(lines, up_x + 1, dy + 5, nav_w - 2, hdr_h - 10, 5, COL_WHITE, 215) end
            if h_dn then draw_rounded_rect(lines, down_x + 1, dy + 5, nav_w - 2, hdr_h - 10, 5, COL_WHITE, 215) end
            draw_text(lines, up_x + nav_w / 2, dy + hdr_h / 2, "▲", 5, math.floor(10 * scale), can_up and (h_up and COL_WHITE or COL_TEXT) or COL_DIM, false, 0)
            draw_text(lines, down_x + nav_w / 2, dy + hdr_h / 2, "▼", 5, math.floor(10 * scale), can_down and (h_dn and COL_WHITE or COL_TEXT) or COL_DIM, false, 0)
            if can_up then add_hitbox(up_x, dy, nav_w, hdr_h, "drawer-page-up", step) end
            if can_down then add_hitbox(down_x, dy, nav_w, hdr_h, "drawer-page-down", step) end
        end

        local name_chars = math.max(18, math.floor((dw - 46) / (fs_small * 0.56)))
        for i = 1, shown_rows do
            local ep = state.episodes[drawer_scroll + i]
            if ep then
                local ry = dy + hdr_h + (i - 1) * row_h
                local is_act = ep.is_active == true
                local is_hov = (mx >= dx + 6 and mx <= dx + dw - 6 and my >= ry and my <= ry + row_h - 4)
                if is_act then
                    draw_rounded_rect(lines, dx + 6, ry + 1, dw - 12, row_h - 5, 6, COL_ACCENT, 185, COL_ACCENT_SOFT, 110, 1)
                elseif is_hov then
                    draw_rounded_rect(lines, dx + 6, ry + 1, dw - 12, row_h - 5, 6, COL_WHITE, 225)
                end
                local title_ep = utf8_truncate(string.format("%d. %s", (ep.index or 0) + 1, ep.name or ""), name_chars)
                draw_text(lines, dx + 14, ry + math.floor(15 * scale), title_ep, 4, fs_small, is_act and COL_WHITE or COL_TEXT, is_act, 0)
                if ep.watch_done == true then
                    draw_text(lines, dx + dw - 14, ry + math.floor(15 * scale), "✓", 6, fs_small, COL_GREEN, true, 0)
                end
                local meta_parts = {}
                if ep.size_text and ep.size_text ~= "" then meta_parts[#meta_parts + 1] = ep.size_text end
                if ep.status_text and ep.status_text ~= "" then meta_parts[#meta_parts + 1] = ep.status_text end
                if ep.watch_text and ep.watch_text ~= "" then meta_parts[#meta_parts + 1] = ep.watch_text end
                local meta = table.concat(meta_parts, "  •  ")
                draw_text(lines, dx + 14, ry + math.floor(31 * scale), utf8_truncate(meta, name_chars + 10), 4, math.floor(11 * scale), COL_MUTED, false, 0)
                local pct = math.max(0, math.min(100, tonumber(ep.progress_pct) or 0))
                local wpct = math.max(0, math.min(100, tonumber(ep.watch_pct) or 0))
                local pw = dw - 28
                draw_rect(lines, dx + 14, ry + row_h - 9, pw, 3, COL_TRACK_BG, 140)
                if pct > 0 then
                    draw_rect(lines, dx + 14, ry + row_h - 9, pw * pct / 100, 3, COL_TORRENT, 20)
                end
                if wpct > 0 then
                    draw_rect(lines, dx + 14, ry + row_h - 10, pw * wpct / 100, 2, COL_WHITE, 10)
                end
                add_hitbox(dx + 6, ry, dw - 12, row_h - 4, "select-ep", ep.index)
            end
        end
    end

    -- 6. Плашки над баром с разнесением по ярусам при нехватке ширины
    local toast_bottom = (visible and bar_y or osd_h) - math.floor(12 * scale)
    local resume_w = 0
    local right_toast_w = 0
    local th = math.floor(36 * scale)

    local has_resume = (state.resume_text and state.resume_text ~= "")
    local has_next = (state.next_ep_text and state.next_ep_text ~= "")
    local has_skip = (not has_next) and (state.skip_label and state.skip_label ~= "")

    if has_resume then
        resume_w = text_px(state.resume_text, fs_small) + math.floor(182 * scale)
    end
    if has_next then
        right_toast_w = text_px(state.next_ep_text, fs_small) + math.floor(194 * scale)
    elseif has_skip then
        right_toast_w = math.max(math.floor(156 * scale), text_px(state.skip_label .. " →", fs_small) + math.floor(36 * scale))
    end

    local stack_toasts = has_resume and (has_next or has_skip) and ((resume_w + right_toast_w + 36) > right_panel_left)

    if has_resume then
        local txt_w = text_px(state.resume_text, fs_small) + math.floor(24 * scale)
        local btn_w = math.floor(122 * scale)
        local x_w = math.floor(28 * scale)
        local tw = txt_w + btn_w + x_w + 18
        local tx = pad_x
        local ty = toast_bottom - th - (stack_toasts and (th + 8) or 0)
        draw_rounded_rect(lines, tx, ty, tw, th, 8, COL_BAR_BG, 30, COL_WHITE, 205, 1)
        draw_text(lines, tx + 12, ty + th / 2, state.resume_text, 4, fs_small, COL_TEXT, true, 0)
        local rbx = tx + txt_w
        local rby = ty + 5
        local rbh = th - 10
        local h_rst = (mx >= rbx and mx <= rbx + btn_w and my >= rby and my <= rby + rbh)
        draw_rounded_rect(lines, rbx, rby, btn_w, rbh, 6, COL_WHITE, h_rst and 195 or 220, COL_WHITE, h_rst and 140 or 185, 1)
        draw_text(lines, rbx + btn_w / 2, ty + th / 2, "Начать сначала", 5, fs_small, h_rst and COL_WHITE or COL_TEXT, true, 0)
        add_hitbox(rbx, rby, btn_w, rbh, "restart")
        local xx = rbx + btn_w + 6
        local h_dx = (mx >= xx and mx <= xx + x_w and my >= ty and my <= ty + th)
        if h_dx then draw_rounded_rect(lines, xx, ty + 6, x_w, th - 12, 6, COL_WHITE, 215) end
        draw_text(lines, xx + x_w / 2, ty + th / 2, "×", 5, fs_main, h_dx and COL_WHITE or COL_MUTED, false, 0)
        add_hitbox(xx, ty, x_w, th, "dismiss-resume")
    end

    if has_next then
        local txt_w = text_px(state.next_ep_text, fs_small) + math.floor(24 * scale)
        local b1_w = math.floor(86 * scale)
        local b2_w = math.floor(72 * scale)
        local tw = txt_w + b1_w + b2_w + 22
        local tx = math.max(pad_x, right_panel_left - tw)
        local ty = toast_bottom - th
        draw_rounded_rect(lines, tx, ty, tw, th, 8, COL_BAR_BG, 30, COL_WHITE, 205, 1)
        draw_text(lines, tx + 12, ty + th / 2, state.next_ep_text, 4, fs_small, COL_TEXT, true, 0)
        local b1x = tx + txt_w
        draw_rounded_rect(lines, b1x, ty + 5, b1_w, th - 10, 6, COL_ACCENT, 20)
        draw_text(lines, b1x + b1_w / 2, ty + th / 2, "Смотреть", 5, fs_small, COL_WHITE, true, 0)
        add_hitbox(b1x, ty + 5, b1_w, th - 10, "next-now")
        local b2x = b1x + b1_w + 6
        draw_rounded_rect(lines, b2x, ty + 5, b2_w, th - 10, 6, COL_WHITE, 220)
        draw_text(lines, b2x + b2_w / 2, ty + th / 2, "Отмена", 5, fs_small, COL_TEXT, false, 0)
        add_hitbox(b2x, ty + 5, b2_w, th - 10, "next-cancel")
    elseif has_skip then
        local label = state.skip_label .. " →"
        local bw = math.max(math.floor(156 * scale), text_px(label, fs_small) + math.floor(32 * scale))
        local bx = math.max(pad_x, right_panel_left - bw)
        local by = toast_bottom - th
        draw_rounded_rect(lines, bx, by, bw, th, 8, COL_ACCENT, 25, COL_WHITE, 180, 1)
        draw_text(lines, bx + bw / 2, by + th / 2, label, 5, fs_small, COL_WHITE, true, 0)
        add_hitbox(bx, by, bw, th, "skip", state.skip_to)
    end

    -- 7. Оверлей-шпаргалка горячих клавиш (? / F1)
    if help_open then
        local hw = math.min(math.floor(580 * scale), math.floor(osd_w - 40))
        local hh = math.min(math.floor(340 * scale), math.floor(osd_h - 60))
        local hx = math.floor((osd_w - hw) / 2)
        local hy = math.floor((osd_h - hh) / 2)
        draw_rounded_rect(lines, hx, hy, hw, hh, 12, COL_BAR_BG, 18, COL_WHITE, 190, 1)
        add_hitbox(hx, hy, hw, hh, "help-bg")
        local h_hdr = math.floor(38 * scale)
        draw_text(lines, hx + 18, hy + h_hdr / 2, "Горячие клавиши", 4, fs_main, COL_TEXT, true, 0)
        local cw = math.floor(34 * scale)
        local hcx = hx + hw - cw
        local h_close_hov = (mx >= hcx and mx <= hx + hw and my >= hy and my <= hy + h_hdr)
        if h_close_hov then
            draw_rounded_rect(lines, hcx + 2, hy + 5, cw - 6, h_hdr - 10, 6, COL_WHITE, 210)
        end
        draw_text(lines, hcx + cw / 2 - 1, hy + h_hdr / 2, "×", 5, fs_main, h_close_hov and COL_WHITE or COL_MUTED, false, 0)
        add_hitbox(hcx, hy, cw, h_hdr, "close-help")
        draw_rect(lines, hx + 14, hy + h_hdr, hw - 28, 1, COL_WHITE, 225)

        local left_col = {
            {"Space / K", "Пауза / Воспроизведение"},
            {"← / →", "Перемотка ±5 с (Shift ±15 с)"},
            {"J / L", "Перемотка ±10 с"},
            {"0–9", "Прыжок на 0%–90%"},
            {"Backspace", "Отмена перемотки"},
            {"[ / ]", "Пред. / след. глава"},
            {", / .", "Шаг на кадр назад / вперёд"},
            {"N / P", "След. / пред. серия"},
        }
        local right_col = {
            {"↑ / ↓", "Громкость ±5%"},
            {"M", "Без звука"},
            {"C", "Вкл. / выкл. субтитры"},
            {"Z / X", "Сдвиг субтитров ±0.1 с"},
            {"E", "Список серий"},
            {"F / F11", "Полный экран"},
            {"S / I", "Скриншот / Инфо о файле"},
            {"H  •  ? / F1", "На главную / Эта справка"},
        }
        local row_step = math.floor((hh - h_hdr - 26) / 8)
        local col_w = math.floor((hw - 44) / 2)
        local fs_h = math.max(10, math.floor(11.5 * scale))
        for i = 1, 8 do
            local ry = hy + h_hdr + 16 + (i - 1) * row_step + row_step / 2
            local l = left_col[i]
            local r = right_col[i]
            if l then
                draw_text(lines, hx + 18, ry, l[1], 4, fs_h, COL_ACCENT_SOFT, true, 0)
                draw_text(lines, hx + 18 + math.floor(96 * scale), ry, l[2], 4, fs_h, COL_TEXT, false, 0)
            end
            if r then
                local rx = hx + 26 + col_w
                draw_text(lines, rx, ry, r[1], 4, fs_h, COL_ACCENT_SOFT, true, 0)
                draw_text(lines, rx + math.floor(96 * scale), ry, r[2], 4, fs_h, COL_TEXT, false, 0)
            end
        end
    end

    overlay.data = table.concat(lines, "\n")
    overlay:update()
end

local function report_visibility(vis)
    if last_reported_visible ~= vis then
        last_reported_visible = vis
        send_action("osc-visible", vis and "1" or "0")
    end
    sync_sub_pos(vis)
end

local function can_auto_hide()
    return (not paused)
        and (not drawer_open)
        and (not help_open)
        and (open_menu == nil)
        and (not seeking)
        and (not vol_dragging)
        and (not mouse_over_ui)
        and (not is_buffering_or_loading())
end

local function bump_visibility()
    visible = true
    report_visibility(true)
    if hide_timer then
        hide_timer:kill()
        hide_timer = nil
    end
    render()
    if can_auto_hide() then
        hide_timer = mp.add_timeout(2.5, function()
            if can_auto_hide() then
                visible = false
                report_visibility(false)
                render()
            end
        end)
    end
end

local function update_mouse_over()
    local bar_h = math.floor(74 * math.max(0.75, math.min(1.4, osd_h / 720)))
    mouse_over_ui = (last_mouse_y >= osd_h - bar_h) or (hit_test(last_mouse_x, last_mouse_y) ~= nil)
end

-- Обработка сообщений из Python
mp.register_script_message("tvp-state", function(json_str)
    local parsed = utils.parse_json(json_str or "")
    if type(parsed) ~= "table" then return end
    for k, v in pairs(parsed) do
        state[k] = v
    end
    if is_buffering_or_loading() and not visible then
        bump_visibility()
    else
        render()
    end
end)

mp.register_script_message("tvp-ping", function(tag)
    mp.commandv("script-message", "tvp-action", "pong", tostring(tag or "ok"))
end)

-- Наблюдение за свойствами mpv
mp.observe_property("osd-dimensions", "native", function(_, d)
    if d and d.w and d.h and d.w > 0 and d.h > 0 then
        osd_w, osd_h = d.w, d.h
        render()
    end
end)
mp.observe_property("time-pos", "number", function(_, v)
    time_pos = v or 0
    if visible or seeking then render() end
end)
mp.observe_property("duration", "number", function(_, v)
    duration = v or 0
    render()
end)
mp.observe_property("pause", "bool", function(_, v)
    paused = v == true
    bump_visibility()
end)
mp.observe_property("volume", "number", function(_, v)
    volume = v or 100
    if visible then render() end
end)
mp.observe_property("mute", "bool", function(_, v)
    muted = v == true
    if visible then render() end
end)
mp.observe_property("speed", "number", function(_, v)
    speed = v or 1.0
    if visible then render() end
end)
mp.observe_property("chapter-list", "native", function(_, v)
    mpv_chapters = type(v) == "table" and v or {}
    if visible then render() end
end)
mp.observe_property("track-list", "native", function(_, v)
    local a, s = {}, {}
    if type(v) == "table" then
        for _, tr in ipairs(v) do
            if tr.type == "audio" then a[#a + 1] = tr
            elseif tr.type == "sub" then s[#s + 1] = tr end
        end
    end
    mpv_audio_tracks, mpv_sub_tracks = a, s
    if visible then render() end
end)
mp.observe_property("demuxer-cache-state", "native", function(_, v)
    if type(v) == "table" and type(v["seekable-ranges"]) == "table" then
        cache_ranges = v["seekable-ranges"]
    else
        cache_ranges = {}
    end
    if visible then render() end
end)

local function apply_vol_slider(mx, data)
    local ratio = math.max(0, math.min(1, (mx - data.x) / math.max(1, data.w)))
    local nv = math.floor(ratio * 130 + 0.5)
    mp.set_property_number("volume", nv)
    if nv > 0 and muted then
        mp.set_property_bool("mute", false)
    end
end

-- Обработка мыши
local function on_mouse_move(mx, my)
    if mx and my then
        last_mouse_x, last_mouse_y = mx, my
    end
    update_mouse_over()

    if vol_dragging then
        for _, b in ipairs(hitboxes) do
            if b.id == "vol-slider" then
                apply_vol_slider(last_mouse_x, b.data)
                break
            end
        end
        bump_visibility()
        return
    end

    if seeking and duration > 0 then
        local bar_hit = nil
        for _, b in ipairs(hitboxes) do
            if b.id == "seekbar" then bar_hit = b; break end
        end
        if bar_hit then
            local scale = math.max(0.75, math.min(1.4, osd_h / 720))
            local dy = seek_start_y - last_mouse_y
            local factor = 1.0
            if dy > 25 * scale then
                factor = math.max(0.15, 1.0 - (dy - 25 * scale) / (180 * scale))
                seek_precise_mode = true
            else
                seek_precise_mode = false
            end
            local dx = last_mouse_x - seek_start_x
            local delta_sec = (dx / math.max(1, bar_hit.data.w)) * duration * factor
            seek_preview_sec = math.max(0, math.min(duration, seek_start_sec + delta_sec))
            local ratio = seek_preview_sec / duration
            local now = mp.get_time()
            if (now - last_preview_seek_time) >= 0.18 and is_ratio_buffered(ratio, seek_preview_sec) then
                last_preview_seek_time = now
                mp.commandv("seek", string.format("%.2f", seek_preview_sec), "absolute+keyframes")
            end
        end
    end

    if press_on_video and not hold_active then
        if math.abs(last_mouse_x - press_x) + math.abs(last_mouse_y - press_y) > 6 then
            if hold_timer then
                hold_timer:kill()
                hold_timer = nil
            end
            press_on_video = false
            send_action("start-window-drag")
            return
        end
    end
    bump_visibility()
end

local function toggle_menu(kind)
    drawer_open = false
    help_open = false
    menu_scroll = 0
    if open_menu == kind then
        open_menu = nil
    else
        open_menu = kind
    end
    bump_visibility()
end

local function on_mouse_down(btn, mx, my)
    if mx and my then last_mouse_x, last_mouse_y = mx, my end
    if btn == "right" then
        local b = hit_test(last_mouse_x, last_mouse_y)
        if not b then
            mp.command("cycle pause")
            bump_visibility()
            return
        end
        if b.id == "menu-audio" then
            cycle_track("audio", -1)
        elseif b.id == "menu-sub" then
            cycle_track("sub", -1)
        elseif b.id == "menu-speed" then
            mp.set_property_number("speed", 1.0)
            mp.osd_message("Скорость: 1×", 1.2)
        end
        return
    end
    if btn ~= "left" then return end

    local b = hit_test(last_mouse_x, last_mouse_y)
    bump_visibility()
    if b then
        if b.id == "seekbar" and duration > 0 then
            open_menu = nil
            seeking = true
            seek_start_x = last_mouse_x
            seek_start_y = last_mouse_y
            local ratio = math.max(0, math.min(1, (last_mouse_x - b.data.x) / math.max(1, b.data.w)))
            seek_start_sec = ratio * duration
            seek_preview_sec = seek_start_sec
            seek_precise_mode = false
            last_preview_seek_time = 0
            render()
        elseif b.id == "vol-slider" then
            vol_dragging = true
            apply_vol_slider(last_mouse_x, b.data)
            render()
        elseif b.id == "toggle-pause" then
            mp.command("cycle pause")
        elseif b.id == "seek-back10" then
            send_action("seek-rel", -10)
        elseif b.id == "seek-fwd10" then
            send_action("seek-rel", 10)
        elseif b.id == "go-home" then
            open_menu = nil
            drawer_open = false
            help_open = false
            send_action("go-home")
        elseif b.id == "open-settings" then
            open_menu = nil
            help_open = false
            send_action("open-settings")
        elseif b.id == "toggle-drawer" then
            open_menu = nil
            help_open = false
            drawer_open = not drawer_open
            if drawer_open then scroll_drawer_to_active() end
            bump_visibility()
        elseif b.id == "close-drawer" then
            drawer_open = false
            bump_visibility()
        elseif b.id == "drawer-page-up" then
            drawer_scroll = math.max(0, drawer_scroll - (tonumber(b.data) or 4))
            bump_visibility()
        elseif b.id == "drawer-page-down" then
            drawer_scroll = drawer_scroll + (tonumber(b.data) or 4)
            bump_visibility()
        elseif b.id == "close-help" then
            help_open = false
            bump_visibility()
        elseif b.id == "select-ep" then
            drawer_open = false
            send_action("select-ep", b.data)
            bump_visibility()
        elseif b.id == "menu-audio" then
            toggle_menu("audio")
        elseif b.id == "menu-sub" then
            toggle_menu("sub")
        elseif b.id == "menu-speed" then
            toggle_menu("speed")
        elseif b.id == "menu-chapters" then
            toggle_menu("chapters")
        elseif b.id == "close-menu" then
            open_menu = nil
            bump_visibility()
        elseif b.id == "menu-item" and type(b.data) == "table" then
            local act = b.data.action
            local arg = b.data.arg
            open_menu = nil
            if act == "pick-audio-id" and arg ~= nil then
                mp.set_property_number("aid", tonumber(arg))
                send_action("audio-changed", arg)
            elseif act == "pick-sub-id" and arg ~= nil then
                if tostring(arg) == "no" then
                    mp.set_property("sid", "no")
                    send_action("sub-changed", "no")
                else
                    mp.set_property_number("sid", tonumber(arg))
                    send_action("sub-changed", arg)
                end
            elseif act == "pick-speed" and arg ~= nil then
                mp.set_property_number("speed", tonumber(arg))
                mp.osd_message(string.format("Скорость: %g×", tonumber(arg)), 1.2)
            elseif act == "seek" and arg ~= nil then
                send_action("seek", arg)
            elseif act == "pick-sub" then
                send_action("pick-sub")
            end
            bump_visibility()
        elseif b.id == "prev-ep" then
            send_action("prev-ep")
        elseif b.id == "next-ep" then
            send_action("next-ep")
        elseif b.id == "prev-chapter" then
            send_action("prev-chapter")
        elseif b.id == "next-chapter" then
            send_action("next-chapter")
        elseif b.id == "toggle-fullscreen" then
            send_action("toggle-fullscreen")
        elseif b.id == "toggle-mute" then
            mp.command("cycle mute")
        elseif b.id == "toggle-time-mode" then
            show_total_time = not show_total_time
            render()
        elseif b.id == "restart" then
            send_action("restart")
        elseif b.id == "dismiss-resume" then
            send_action("dismiss-resume")
        elseif b.id == "skip" then
            send_action("skip", b.data)
        elseif b.id == "next-now" then
            send_action("next-now")
        elseif b.id == "next-cancel" then
            send_action("next-cancel")
        end
        press_on_video = false
        return
    end

    if open_menu or drawer_open or help_open then
        open_menu = nil
        drawer_open = false
        help_open = false
        bump_visibility()
        press_on_video = false
        return
    end

    press_on_video = true
    press_x, press_y = last_mouse_x, last_mouse_y
    hold_active = false
    if hold_timer then hold_timer:kill() end
    hold_timer = mp.add_timeout(0.5, function()
        if press_on_video and not paused then
            hold_active = true
            hold_prev_speed = speed
            hold_target_speed = (speed < 2.0) and 2.0 or next_speed_rung(speed, 1)
            mp.set_property_number("speed", hold_target_speed)
            render()
        end
    end)
end

local function on_mouse_up(btn, mx, my)
    if mx and my then last_mouse_x, last_mouse_y = mx, my end
    if btn ~= "left" then return end
    if vol_dragging then
        vol_dragging = false
        bump_visibility()
        return
    end
    if seeking then
        seeking = false
        seek_precise_mode = false
        local target = seek_preview_sec
        send_action("seek", string.format("%.2f", target))
        bump_visibility()
        return
    end
    if hold_timer then
        hold_timer:kill()
        hold_timer = nil
    end
    if hold_active then
        hold_active = false
        if hold_prev_speed then
            mp.set_property_number("speed", hold_prev_speed)
            hold_prev_speed = nil
        end
        press_on_video = false
        render()
        return
    end
    if press_on_video then
        press_on_video = false
        if click_timer then click_timer:kill(); click_timer = nil end
    end
end

local function on_mouse_dbl(mx, my)
    if mx and my then last_mouse_x, last_mouse_y = mx, my end
    if click_timer then click_timer:kill(); click_timer = nil end
    if hold_timer then hold_timer:kill(); hold_timer = nil end
    press_on_video = false
    local b = hit_test(last_mouse_x, last_mouse_y)
    if not b then
        send_action("toggle-fullscreen")
    end
end

local function on_mouse_wheel(dir, mx, my)
    if mx and my then last_mouse_x, last_mouse_y = mx, my end
    local b = hit_test(last_mouse_x, last_mouse_y)
    if b and (b.id == "drawer-bg" or b.id == "select-ep") then
        drawer_scroll = (dir > 0) and math.max(0, drawer_scroll - 1) or (drawer_scroll + 1)
        render()
        return
    end
    if b and (b.id == "menu-bg" or b.id == "menu-item") then
        menu_scroll = (dir > 0) and math.max(0, menu_scroll - 1) or (menu_scroll + 1)
        render()
        return
    end
    local nv = math.max(0, math.min(130, volume + (dir > 0 and 5 or -5)))
    mp.set_property_number("volume", nv)
    if dir > 0 and nv > 0 and muted then
        mp.set_property_bool("mute", false)
    end
    mp.osd_message(string.format("Громкость: %d%%", math.floor(nv + 0.5)), 1.0)
    bump_visibility()
end

local function on_mouse_leave()
    last_mouse_x, last_mouse_y = -1, -1
    mouse_over_ui = false
    vol_dragging = false
    if seeking then
        seeking = false
        seek_precise_mode = false
        render()
    end
    if can_auto_hide() then
        if hide_timer then
            hide_timer:kill()
            hide_timer = nil
        end
        hide_timer = mp.add_timeout(2.5, function()
            if can_auto_hide() then
                visible = false
                report_visibility(false)
                render()
            end
        end)
    end
end

-- Сообщения из Qt (на Windows --wid дочернее окно mpv имеет WS_DISABLED и не получает ввод)
mp.register_script_message("tvp-mouse", function(kind, nx_s, ny_s, arg)
    local nx = tonumber(nx_s) or 0
    local ny = tonumber(ny_s) or 0
    local mx = nx * osd_w
    local my = ny * osd_h
    if kind == "move" then
        on_mouse_move(mx, my)
    elseif kind == "down" then
        on_mouse_down(arg or "left", mx, my)
    elseif kind == "up" then
        on_mouse_up(arg or "left", mx, my)
    elseif kind == "dbl" then
        on_mouse_dbl(mx, my)
    elseif kind == "wheel" then
        on_mouse_wheel(tonumber(arg) or 1, mx, my)
    elseif kind == "leave" then
        on_mouse_leave()
    end
end)

mp.register_script_message("tvp-cmd", function(cmd)
    if cmd == "show" then
        bump_visibility()
    elseif cmd == "toggle-drawer" then
        open_menu = nil
        help_open = false
        drawer_open = not drawer_open
        if drawer_open then scroll_drawer_to_active() end
        bump_visibility()
    elseif cmd == "toggle-help" then
        open_menu = nil
        drawer_open = false
        help_open = not help_open
        bump_visibility()
    elseif cmd == "open-menu-audio" then
        toggle_menu("audio")
    elseif cmd == "open-menu-sub" then
        toggle_menu("sub")
    elseif cmd == "close-drawer" then
        if help_open then
            help_open = false
            bump_visibility()
        elseif open_menu then
            open_menu = nil
            bump_visibility()
        elseif drawer_open then
            drawer_open = false
            bump_visibility()
        else
            send_action("exit-fullscreen")
        end
    elseif cmd == "reset-ui" then
        open_menu = nil
        drawer_open = false
        help_open = false
        seeking = false
        seek_precise_mode = false
        vol_dragging = false
        render()
    end
end)

-- Прямые привязки на случай автономного запуска mpv без --wid
mp.add_forced_key_binding("MOUSE_MOVE", "tvp-mouse-move", function()
    local mx, my = mp.get_mouse_pos()
    on_mouse_move(mx, my)
end)

mp.add_forced_key_binding("MBTN_LEFT", "tvp-mbtn-left", function(ev)
    local mx, my = mp.get_mouse_pos()
    if ev.event == "down" then
        on_mouse_down("left", mx, my)
    elseif ev.event == "up" then
        on_mouse_up("left", mx, my)
    end
end, {complex = true})

mp.add_forced_key_binding("MBTN_LEFT_DBL", "tvp-mbtn-dbl", function()
    local mx, my = mp.get_mouse_pos()
    on_mouse_dbl(mx, my)
end)

mp.add_forced_key_binding("MBTN_RIGHT", "tvp-mbtn-right", function()
    local mx, my = mp.get_mouse_pos()
    on_mouse_down("right", mx, my)
end)

mp.add_forced_key_binding("WHEEL_UP", "tvp-wheel-up", function()
    local mx, my = mp.get_mouse_pos()
    on_mouse_wheel(1, mx, my)
end)

mp.add_forced_key_binding("WHEEL_DOWN", "tvp-wheel-down", function()
    local mx, my = mp.get_mouse_pos()
    on_mouse_wheel(-1, mx, my)
end)

-- Горячие клавиши (работают даже когда фокус в дочернем HWND mpv)
mp.add_forced_key_binding("SPACE", "tvp-space", function() mp.command("cycle pause") end)
mp.add_forced_key_binding("k", "tvp-k", function() mp.command("cycle pause") end)
mp.add_forced_key_binding("LEFT", "tvp-left", function() send_action("seek-rel", -5) end)
mp.add_forced_key_binding("RIGHT", "tvp-right", function() send_action("seek-rel", 5) end)
mp.add_forced_key_binding("Shift+LEFT", "tvp-sleft", function() send_action("seek-rel", -15) end)
mp.add_forced_key_binding("Shift+RIGHT", "tvp-sright", function() send_action("seek-rel", 15) end)
mp.add_forced_key_binding("j", "tvp-j", function() send_action("seek-rel", -10) end)
mp.add_forced_key_binding("l", "tvp-l", function() send_action("seek-rel", 10) end)
mp.add_forced_key_binding("UP", "tvp-up", function()
    local nv = math.min(130, volume + 5)
    mp.set_property_number("volume", nv)
    if nv > 0 and muted then
        mp.set_property_bool("mute", false)
    end
    mp.osd_message(string.format("Громкость: %d%%", math.floor(nv + 0.5)), 1.0)
end)
mp.add_forced_key_binding("DOWN", "tvp-down", function()
    local nv = math.max(0, volume - 5)
    mp.set_property_number("volume", nv)
    mp.osd_message(string.format("Громкость: %d%%", math.floor(nv + 0.5)), 1.0)
end)
mp.add_forced_key_binding("m", "tvp-mute", function() mp.command("cycle mute") end)
mp.add_forced_key_binding("f", "tvp-fs", function() send_action("toggle-fullscreen") end)
mp.add_forced_key_binding("F11", "tvp-f11", function() send_action("toggle-fullscreen") end)
mp.add_forced_key_binding("Alt+ENTER", "tvp-alt-enter", function() send_action("toggle-fullscreen") end)
mp.add_forced_key_binding("Alt+KP_ENTER", "tvp-alt-kp-enter", function() send_action("toggle-fullscreen") end)
for d = 0, 9 do
    mp.add_forced_key_binding(tostring(d), "tvp-digit-" .. tostring(d), function()
        if duration > 0 then
            send_action("seek", string.format("%.2f", duration * (d / 10)))
            mp.osd_message(string.format("%d%%", d * 10), 1.0)
        end
    end)
end
mp.add_forced_key_binding("ESC", "tvp-esc", function()
    if help_open then
        help_open = false
        bump_visibility()
    elseif open_menu then
        open_menu = nil
        bump_visibility()
    elseif drawer_open then
        drawer_open = false
        bump_visibility()
    else
        send_action("exit-fullscreen")
    end
end)
mp.add_forced_key_binding("F1", "tvp-help-f1", function()
    open_menu = nil
    drawer_open = false
    help_open = not help_open
    bump_visibility()
end)
mp.add_forced_key_binding("?", "tvp-help-q", function()
    open_menu = nil
    drawer_open = false
    help_open = not help_open
    bump_visibility()
end)
mp.add_forced_key_binding("n", "tvp-next-ep", function() send_action("next-ep") end)
mp.add_forced_key_binding("p", "tvp-prev-ep", function() send_action("prev-ep") end)
mp.add_forced_key_binding("[", "tvp-prev-ch", function() send_action("prev-chapter") end)
mp.add_forced_key_binding("]", "tvp-next-ch", function() send_action("next-chapter") end)
mp.add_forced_key_binding(",", "tvp-frame-back", function() mp.command("frame-back-step") end)
mp.add_forced_key_binding(".", "tvp-frame-fwd", function() mp.command("frame-step") end)
mp.add_forced_key_binding("c", "tvp-subs", function() send_action("toggle-subs") end)
mp.add_forced_key_binding("BS", "tvp-undo", function() send_action("undo-seek") end)
mp.add_forced_key_binding("Ctrl+z", "tvp-undo2", function() send_action("undo-seek") end)
mp.add_forced_key_binding("e", "tvp-ep-list", function()
    open_menu = nil
    help_open = false
    drawer_open = not drawer_open
    if drawer_open then scroll_drawer_to_active() end
    bump_visibility()
end)
mp.add_forced_key_binding("h", "tvp-home", function()
    open_menu = nil
    drawer_open = false
    help_open = false
    send_action("go-home")
end)
mp.add_forced_key_binding("z", "tvp-sub-dec", function() send_action("sub-delay-delta", -0.1) end)
mp.add_forced_key_binding("x", "tvp-sub-inc", function() send_action("sub-delay-delta", 0.1) end)
mp.add_forced_key_binding("s", "tvp-shot", function() send_action("screenshot") end)
mp.add_forced_key_binding("i", "tvp-info", function() send_action("media-info") end)

-- Дублирование основных хоткеев для русской раскладки (ЙЦУКЕН)
local RU_BINDINGS = {
    {"л", "tvp-ru-k", function() mp.command("cycle pause") end},
    {"ь", "tvp-ru-m", function() mp.command("cycle mute") end},
    {"а", "tvp-ru-f", function() send_action("toggle-fullscreen") end},
    {"т", "tvp-ru-n", function() send_action("next-ep") end},
    {"з", "tvp-ru-p", function() send_action("prev-ep") end},
    {"с", "tvp-ru-c", function() send_action("toggle-subs") end},
    {"у", "tvp-ru-e", function()
        open_menu = nil
        help_open = false
        drawer_open = not drawer_open
        if drawer_open then scroll_drawer_to_active() end
        bump_visibility()
    end},
    {"р", "tvp-ru-h", function()
        open_menu = nil
        drawer_open = false
        help_open = false
        send_action("go-home")
    end},
    {"я", "tvp-ru-z", function() send_action("sub-delay-delta", -0.1) end},
    {"ч", "tvp-ru-x", function() send_action("sub-delay-delta", 0.1) end},
    {"ы", "tvp-ru-s", function() send_action("screenshot") end},
    {"ш", "tvp-ru-i", function() send_action("media-info") end},
    {"о", "tvp-ru-j", function() send_action("seek-rel", -10) end},
    {"д", "tvp-ru-l", function() send_action("seek-rel", 10) end},
    {"х", "tvp-ru-lb", function() send_action("prev-chapter") end},
    {"ъ", "tvp-ru-rb", function() send_action("next-chapter") end},
    {"б", "tvp-ru-comma", function() mp.command("frame-back-step") end},
    {"ю", "tvp-ru-dot", function() mp.command("frame-step") end},
    {"Ctrl+я", "tvp-ru-undo", function() send_action("undo-seek") end},
}
for _, bind in ipairs(RU_BINDINGS) do
    pcall(mp.add_forced_key_binding, bind[1], bind[2], bind[3])
end

render()
