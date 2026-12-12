#pragma once

#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>
#include <lvgl.h>
#include <memory>
#include <string>
#include "display.h"
#include "expression_emote.h"

namespace emote {

// Flush progress, for a board that wants to notice a display which has stopped flushing.
// GetMicrosecondsSinceLastFlush returns -1 before the first flush, which is not the same
// answer as a large number.
uint32_t GetFlushCount();
int64_t GetMicrosecondsSinceLastFlush();

class EmoteDisplay : public Display {
public:
    using Display::SetPreviewImage;

    EmoteDisplay(esp_lcd_panel_handle_t panel, esp_lcd_panel_io_handle_t panel_io, int width,
                 int height);
    virtual ~EmoteDisplay();

    virtual bool SetEmotion(const char* emotion) override;
    virtual void SetStatus(const char* status) override;
    virtual void SetChatMessage(const char* role, const char* content) override;
    virtual void SetTheme(Theme* theme) override;
    virtual void ShowNotification(const char* notification, int duration_ms = 3000) override;
    virtual void UpdateStatusBar(bool update_all = false) override;
    virtual void SetPowerSaveMode(bool on) override;
    virtual void SetPreviewImage(const void* image);
    virtual void SetLyrics(const char* const* rows, int row_count, int hot_from, int hot_to,
                           float progress) override;
    virtual void ClearLyrics() override;

    bool StopAnimDialog();
    virtual bool InsertAnimDialog(const char* emoji_name, uint32_t duration_ms) override;
    virtual bool MountAssets(const char* partition_label) override;
    virtual void UnmountAssets() override;
    virtual bool GetAssetData(const std::string& name, const uint8_t*& data, size_t& size) override;
    virtual void LoadAssets() override;

    void RefreshAll();

    // Get emote handle for internal use
    emote_handle_t GetEmoteHandle() const { return emote_handle_; }

private:
    virtual bool Lock(int timeout_ms = 0) override;
    virtual void Unlock() override;

    // 가사 패널(최대 4줄 + 진행 바). 런타임에 라벨을 만들어 쓴다.
    static constexpr int kLyricsMaxRows = 4;
    void InitLyricsUi();
    void UpdateLyricsLayoutLocked(int rows = 1);

    emote_handle_t emote_handle_ = nullptr;
    lv_font_t* lyrics_font_ = nullptr;
    gfx_obj_t* lyrics_line_[kLyricsMaxRows] = {nullptr, nullptr, nullptr, nullptr};
    gfx_obj_t* lyrics_bar_ = nullptr;
    int lyrics_panel_y_ = 138;   // 첫 줄 상단 y
    int lyrics_line_h_ = 30;     // 폰트 line_height
    int lyrics_bar_h_ = 3;
};

}  // namespace emote
