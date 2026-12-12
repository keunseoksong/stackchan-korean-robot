#include "emote_display.h"

// Standard C++ headers
#include <algorithm>
#include <atomic>
#include <cinttypes>
#include <cstring>
#include <memory>
#include <tuple>
#include <unordered_map>

// Standard C headers
#include <sys/time.h>
#include <time.h>

// ESP-IDF headers
#include <esp_lcd_panel_io.h>
#include <esp_log.h>
#include <esp_timer.h>
#include <lvgl.h>

// FreeRTOS headers
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

// Project headers
#include "assets.h"
#include "assets/lang_config.h"
#include "board.h"
#include "expression_emote.h"
#include "gfx.h"
#include "widget/gfx_font_lvgl.h"
#include "widget/gfx_label.h"

namespace emote {

// ============================================================================
// Constants and Type Definitions
// ============================================================================

static const char* TAG = "EmoteDisplay";

// ============================================================================
// Forward Declarations
// ============================================================================

class EmoteDisplay;

// ============================================================================
// Helper Functions
// ============================================================================

static bool OnFlushIoReady(const esp_lcd_panel_io_handle_t panel_io,
                           esp_lcd_panel_io_event_data_t* const edata, void* user_ctx) {
    emote_handle_t handle = static_cast<emote_handle_t>(user_ctx);
    if (handle) {
        emote_notify_flush_finished(handle);
    }
    return true;
}

// Flush bookkeeping, so that a display which has stopped flushing can be noticed.
//
// Nothing in the tree watches the render task: no task is subscribed to the task watchdog and
// CONFIG_ESP_TASK_WDT_PANIC is off, and a task blocked on an event group yields the CPU, so the
// idle-task watchdog sees nothing wrong. These two values are the minimum a board needs to tell
// a live display from a wedged one.
static std::atomic<uint32_t> s_flush_count{0};
static std::atomic<int64_t> s_last_flush_us{0};

// Flush callback for emote
static void OnFlushCallback(int x_start, int y_start, int x_end, int y_end, const void* data,
                            emote_handle_t handle) {
    esp_lcd_panel_handle_t panel = (esp_lcd_panel_handle_t)emote_get_user_data(handle);

    // Every exit from here must end in a flush-finished report, one way or the other.
    //
    // The renderer clears the flush-done bit, calls this, then waits on that bit with
    // portMAX_DELAY (esp_emote_gfx, gfx_render.c) - and the only thing that sets it is
    // emote_notify_flush_finished, which is reached only from the panel's on_color_trans_done
    // callback. So a block that never reaches the bus is not a dropped frame: the render task
    // waits for it forever, holding the graphics lock, and every caller of gfx_emote_lock
    // queues up behind it. The device keeps answering pings and WebSocket pongs the whole
    // time, because those are other tasks - so it looks alive and the screen is simply frozen
    // on one frame. Reporting completion here is safe: the bit is set before the renderer
    // reaches its wait, and a pre-set bit makes that wait return at once.
    if (panel == nullptr) {
        emote_notify_flush_finished(handle);
        return;
    }

    esp_err_t err = esp_lcd_panel_draw_bitmap(panel, x_start, y_start, x_end, y_end, data);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "draw_bitmap failed (%s) for (%d,%d)-(%d,%d); reporting flush done so the "
                      "render task is not left waiting for a transfer that never started",
                 esp_err_to_name(err), x_start, y_start, x_end, y_end);
        emote_notify_flush_finished(handle);
        return;
    }

    s_flush_count.fetch_add(1, std::memory_order_relaxed);
    s_last_flush_us.store(esp_timer_get_time(), std::memory_order_relaxed);
}

uint32_t GetFlushCount() {
    return s_flush_count.load(std::memory_order_relaxed);
}

int64_t GetMicrosecondsSinceLastFlush() {
    int64_t last = s_last_flush_us.load(std::memory_order_relaxed);
    if (last == 0) {
        return -1;  // nothing has been flushed yet; not the same as "a long time ago"
    }
    return esp_timer_get_time() - last;
}

// ============================================================================
// Graphics Initialization Functions
// ============================================================================

static emote_handle_t InitializeEmote(const esp_lcd_panel_handle_t panel, const int width,
                                      const int height) {
    if (!panel) {
        ESP_LOGE(TAG, "Invalid panel");
        return nullptr;
    }

    emote_config_t emote_cfg = {
        .flags =
            {
                .swap = true,
                .double_buffer = true,
                .buff_dma = false,
            },
        .gfx_emote =
            {
                .h_res = width,
                .v_res = height,
                .fps = 30,
            },
        .buffers =
            {
                .buf_pixels = static_cast<size_t>(width * 16),
            },
        .task =
            {
                .task_priority = 5,
                .task_stack = 6 * 1024,
                .task_affinity = 0,
                .task_stack_in_ext = false,
            },
        .flush_cb = OnFlushCallback,
        .user_data = (void*)panel,
    };

    emote_handle_t emote_handle = emote_init(&emote_cfg);
    if (!emote_handle) {
        ESP_LOGE(TAG, "Failed to initialize emote");
        return nullptr;
    }

    return emote_handle;
}

// ============================================================================
// EmoteDisplay Class Implementation
// ============================================================================

EmoteDisplay::EmoteDisplay(const esp_lcd_panel_handle_t panel,
                           const esp_lcd_panel_io_handle_t panel_io, const int width,
                           const int height) {
    emote_handle_ = InitializeEmote(panel, width, height);

    const esp_lcd_panel_io_callbacks_t cbs = {
        .on_color_trans_done = OnFlushIoReady,
    };
    esp_lcd_panel_io_register_event_callbacks(panel_io, &cbs, emote_handle_);
}

EmoteDisplay::~EmoteDisplay() {
    if (emote_handle_) {
        emote_deinit(emote_handle_);
        emote_handle_ = nullptr;
    }
}

bool EmoteDisplay::SetEmotion(const char* const emotion) {
    ESP_LOGI(TAG, "SetEmotion: %s", emotion);
    if (emote_handle_ == nullptr || emotion == nullptr || strlen(emotion) == 0) {
        return false;
    }
    // The result was already being produced and discarded. An emotion the mounted asset pack
    // does not carry fails inside emote_set_emoji_animation, and callers had no way to find
    // out: an MCP tool, a server-driven emotion or a board's own avatar mapping all saw the
    // same silence as a success.
    esp_err_t err = emote_set_anim_emoji(emote_handle_, emotion);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "emotion \"%s\" not set: %s", emotion, esp_err_to_name(err));
        return false;
    }
    return true;
}

void EmoteDisplay::SetChatMessage(const char* const role, const char* const content) {
    ESP_LOGI(TAG, "SetChatMessage: %s, %s", role, content);
    if (emote_handle_ && content && strlen(content) > 0) {
        if ((std::strcmp(role, "system") == 0) && std::strstr(content, "xiaozhi.me")) {
            size_t len = strlen(content);
            char* new_content = new char[len + 1];
            strcpy(new_content, content);
            std::replace(new_content, new_content + len, static_cast<char>(0x0A),
                         static_cast<char>(0x20));
            emote_set_event_msg(emote_handle_, EMOTE_MGR_EVT_SYS, new_content);
            delete[] new_content;
        } else {
            emote_set_event_msg(emote_handle_, EMOTE_MGR_EVT_SPEAK, content);
        }
    }
}

void EmoteDisplay::SetStatus(const char* const status) {
    ESP_LOGI(TAG, "SetStatus: %s", status);
    if (emote_handle_ && status && strlen(status) > 0) {
        if (std::strcmp(status, Lang::Strings::LISTENING) == 0) {
            emote_set_event_msg(emote_handle_, EMOTE_MGR_EVT_LISTEN, NULL);
        } else if (std::strcmp(status, Lang::Strings::STANDBY) == 0) {
            emote_set_event_msg(emote_handle_, EMOTE_MGR_EVT_IDLE, NULL);
        } else if (std::strcmp(status, Lang::Strings::SPEAKING) == 0) {
            emote_set_event_msg(emote_handle_, EMOTE_MGR_EVT_SPEAK, NULL);
        } else if (std::strcmp(status, Lang::Strings::ERROR) == 0) {
            emote_set_event_msg(emote_handle_, EMOTE_MGR_EVT_SET, NULL);
        }
    }
}

void EmoteDisplay::ShowNotification(const char* notification, int duration_ms) {
    ESP_LOGI(TAG, "ShowNotification: %s", notification);
    if (emote_handle_ && notification && strlen(notification) > 0) {
        emote_set_event_msg(emote_handle_, EMOTE_MGR_EVT_SYS, notification);
    }
}

void EmoteDisplay::UpdateStatusBar(bool update_all) {
    ESP_LOGD(TAG, "UpdateStatusBar: %s", update_all ? "true" : "false");
    if (!emote_handle_) {
        return;
    }
}

void EmoteDisplay::SetPowerSaveMode(bool on) {
    ESP_LOGI(TAG, "SetPowerSaveMode: %s", on ? "ON" : "OFF");
    if (!emote_handle_) {
        return;
    }
}

void EmoteDisplay::SetPreviewImage(const void* image) {
    if (image) {
        ESP_LOGI(TAG, "SetPreviewImage: Preview image not supported, using default icon");
    }
}

bool EmoteDisplay::MountAssets(const char* partition_label) {
    if (emote_handle_ == nullptr || partition_label == nullptr) {
        return false;
    }
    const emote_data_t data = {
        .type = EMOTE_SOURCE_PARTITION,
        .source =
            {
                .partition_label = partition_label,
            },
        .flags =
            {
                .mmap_enable = true,
            },
    };
    return emote_mount_assets(emote_handle_, &data) == ESP_OK;
}

void EmoteDisplay::UnmountAssets() {
    if (emote_handle_ != nullptr) {
        emote_unmount_assets(emote_handle_);
    }
}

bool EmoteDisplay::GetAssetData(const std::string& name, const uint8_t*& data, size_t& size) {
    if (emote_handle_ == nullptr) {
        return false;
    }
    return emote_get_asset_data_by_name(emote_handle_, name.c_str(), &data, &size) == ESP_OK;
}

void EmoteDisplay::LoadAssets() {
    if (emote_handle_ != nullptr) {
        emote_load_assets(emote_handle_);
        // 가사 라벨은 자산(폰트)이 마운트된 뒤에 만들어야 한다.
        InitLyricsUi();
    }
}

void EmoteDisplay::SetTheme(Theme* const theme) { ESP_LOGI(TAG, "SetTheme: %p", theme); }

bool EmoteDisplay::Lock(const int timeout_ms) {
    (void)timeout_ms;
    return true;
}

void EmoteDisplay::Unlock() {}

bool EmoteDisplay::StopAnimDialog() {
    ESP_LOGI(TAG, "StopAnimDialog");
    if (emote_handle_) {
        // esp_err_t, where ESP_OK is 0: returned as bool it reports false on success and true on
        // failure. GetAssetData and SetEmotion compare against ESP_OK for the same reason.
        return emote_stop_anim_dialog(emote_handle_) == ESP_OK;
    }
    return false;
}

bool EmoteDisplay::InsertAnimDialog(const char* emoji_name, uint32_t duration_ms) {
    ESP_LOGI(TAG, "InsertAnimDialog: %s, %" PRIu32, emoji_name, duration_ms);
    if (emote_handle_ && emoji_name) {
        return emote_insert_anim_dialog(emote_handle_, emoji_name, duration_ms) == ESP_OK;
    }
    return false;
}

void EmoteDisplay::RefreshAll() {
    if (emote_handle_) {
        emote_notify_all_refresh(emote_handle_);
        return;
    }
}

// ============================================================================
// 가사 패널 (노래방 표시) — 런타임 라벨 3줄 + 진행 바
// ============================================================================
static constexpr const char* kLyricsFontFile = "font_puhui_kr_30_4.bin";
static constexpr uint32_t kLyricsColorDim = 0xFFFFFF;  // 이전/다음 줄(흰색)
static constexpr uint32_t kLyricsColorHot = 0x00B3FF;  // 현재 줄 + 진행 바(패널이 BGR이라 R/B 교환 → 화면 #FFB300)
static constexpr int kLyricsBarH = 3;

void EmoteDisplay::InitLyricsUi() {
    if (emote_handle_ == nullptr) {
        return;
    }

    const uint8_t* font_data = nullptr;
    size_t font_size = 0;
    if (emote_get_asset_data_by_name(emote_handle_, kLyricsFontFile, &font_data, &font_size) != ESP_OK ||
        font_data == nullptr) {
        ESP_LOGW(TAG, "lyrics: font not in assets (%s)", kLyricsFontFile);
        return;
    }
    lyrics_font_ = gfx_font_lv_load_from_binary(const_cast<uint8_t*>(font_data));
    if (lyrics_font_ == nullptr) {
        ESP_LOGW(TAG, "lyrics: font load failed (%s)", kLyricsFontFile);
        return;
    }
    lyrics_line_h_ = lyrics_font_->line_height > 0 ? lyrics_font_->line_height : 24;

    static const char* names[kLyricsMaxRows] = {"lyrics_r0", "lyrics_r1", "lyrics_r2", "lyrics_r3"};
    emote_lock(emote_handle_);
    for (int i = 0; i < kLyricsMaxRows; ++i) {
        lyrics_line_[i] = emote_create_obj_by_type(emote_handle_, EMOTE_OBJ_TYPE_LABEL, names[i]);
        if (lyrics_line_[i] == nullptr) {
            ESP_LOGW(TAG, "lyrics: create %s failed", names[i]);
            continue;
        }
        gfx_label_set_font(lyrics_line_[i], (gfx_font_t)lyrics_font_);
        gfx_label_set_text_align(lyrics_line_[i], GFX_TEXT_ALIGN_CENTER);
        gfx_label_set_long_mode(lyrics_line_[i], GFX_LABEL_LONG_CLIP);
        gfx_label_set_color(lyrics_line_[i], GFX_COLOR_HEX(kLyricsColorDim));
        // 얼굴 위에 겹쳐도 읽히도록 각 줄에 검은 배경을 깐다.
        gfx_label_set_bg_color(lyrics_line_[i], GFX_COLOR_HEX(0x000000));
        gfx_label_set_bg_enable(lyrics_line_[i], true);
        gfx_label_set_text(lyrics_line_[i], "");
        gfx_obj_set_visible(lyrics_line_[i], false);
    }

    lyrics_bar_ = emote_create_obj_by_type(emote_handle_, EMOTE_OBJ_TYPE_LABEL, "lyrics_bar");
    if (lyrics_bar_ != nullptr) {
        gfx_label_set_text(lyrics_bar_, "");
        gfx_label_set_bg_color(lyrics_bar_, GFX_COLOR_HEX(kLyricsColorHot));
        gfx_label_set_bg_enable(lyrics_bar_, true);
        gfx_obj_set_size(lyrics_bar_, 1, kLyricsBarH);
        gfx_obj_set_visible(lyrics_bar_, false);
    }

    UpdateLyricsLayoutLocked();
    emote_unlock(emote_handle_);

    ESP_LOGI(TAG, "lyrics UI ready (line_h=%d, %dx%d)", lyrics_line_h_, width(), height());
}

void EmoteDisplay::UpdateLyricsLayoutLocked(int rows) {
    const int screen_w = width() > 0 ? width() : 320;
    const int screen_h = height() > 0 ? height() : 240;
    const int margin = 8;
    int n = rows;
    if (n < 1) {
        n = 1;
    } else if (n > kLyricsMaxRows) {
        n = kLyricsMaxRows;
    }
    const int block_h = n * lyrics_line_h_;
    // 화면 하단에 붙인다 — 남는 위쪽은 비우고, 아래에 다른 오브젝트가 비집고 나올 틈을 없앤다.
    const int bar_y = screen_h - 6 - kLyricsBarH;
    int y = bar_y - 4 - block_h;
    if (y < 0) {
        y = 0;
    }
    for (int i = 0; i < kLyricsMaxRows; ++i) {
        if (lyrics_line_[i] != nullptr) {
            gfx_obj_align(lyrics_line_[i], GFX_ALIGN_TOP_LEFT, margin, y + i * lyrics_line_h_);
            gfx_obj_set_size(lyrics_line_[i], (uint16_t)(screen_w - margin * 2), (uint16_t)lyrics_line_h_);
        }
    }
    lyrics_panel_y_ = y;
    if (lyrics_bar_ != nullptr) {
        gfx_obj_align(lyrics_bar_, GFX_ALIGN_TOP_LEFT, margin, bar_y);
    }
}

void EmoteDisplay::SetLyrics(const char* const* rows, int row_count, int hot_from, int hot_to,
                             const float progress) {
    if (emote_handle_ == nullptr || lyrics_line_[0] == nullptr) {
        return;
    }
    int n = row_count;
    if (n < 0) {
        n = 0;
    } else if (n > kLyricsMaxRows) {
        n = kLyricsMaxRows;
    }

    emote_lock(emote_handle_);
    // 가사가 뜨는 동안은 얼굴(눈)을 숨겨 글자와 겹치지 않게 한다.
    emote_set_anim_visible(emote_handle_, n > 0);
    for (int i = 0; i < kLyricsMaxRows; ++i) {
        if (lyrics_line_[i] == nullptr) {
            continue;
        }
        const bool used = (i < n) && rows != nullptr && rows[i] != nullptr && rows[i][0] != '\0';
        if (used) {
            gfx_label_set_text(lyrics_line_[i], rows[i]);
        } else {
            gfx_label_set_text(lyrics_line_[i], "");
        }
        const bool hot = used && i >= hot_from && i <= hot_to;
        gfx_label_set_color(lyrics_line_[i], GFX_COLOR_HEX(hot ? kLyricsColorHot : kLyricsColorDim));
        gfx_obj_set_visible(lyrics_line_[i], used);
    }
    UpdateLyricsLayoutLocked(n);
    if (lyrics_bar_ != nullptr) {
        float p = progress;
        if (p < 0.0f) {
            p = 0.0f;
        } else if (p > 1.0f) {
            p = 1.0f;
        }
        const int screen_w = width() > 0 ? width() : 320;
        int bar_w = (int)((screen_w - 20) * p);
        if (bar_w < 1) {
            bar_w = 1;
        }
        gfx_obj_set_size(lyrics_bar_, (uint16_t)bar_w, kLyricsBarH);
        gfx_obj_set_visible(lyrics_bar_, n > 0);
    }
    emote_unlock(emote_handle_);
}

void EmoteDisplay::ClearLyrics() {
    if (emote_handle_ == nullptr) {
        return;
    }
    emote_lock(emote_handle_);
    for (auto* line : lyrics_line_) {
        if (line != nullptr) {
            gfx_label_set_text(line, "");
            gfx_obj_set_visible(line, false);
        }
    }
    if (lyrics_bar_ != nullptr) {
        gfx_obj_set_visible(lyrics_bar_, false);
    }
    // 얼굴을 되돌린다.
    emote_set_anim_visible(emote_handle_, true);
    emote_unlock(emote_handle_);
}

}  // namespace emote
