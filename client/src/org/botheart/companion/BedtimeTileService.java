package org.botheart.companion;

import android.app.PendingIntent;
import android.content.Intent;
import android.service.quicksettings.Tile;
import android.service.quicksettings.TileService;

/** HyperOS / Android 控制中心快捷磁贴：一键开关「睡前守护」。 */
public final class BedtimeTileService extends TileService {
    @Override
    public void onStartListening() {
        super.onStartListening();
        syncTile();
    }

    @Override
    public void onClick() {
        super.onClick();
        Runnable toggle = () -> {
            var store = new FocusStore(this);
            if (store.bedtimeEnabled()) {
                FocusService.disableBedtime(this);
                syncTile();
                CompanionWidgetProvider.requestUpdate(this);
            } else {
                boolean started = FocusService.enableBedtime(this);
                if (!started) {
                    var open = new Intent(this, ComposeActivity.class)
                            .putExtra(CompanionWidgetProvider.SECTION_EXTRA, "bedtime")
                            .setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
                    var pending = PendingIntent.getActivity(
                            this, 821, open, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
                    startActivityAndCollapse(pending);
                    return;
                }
                syncTile();
                CompanionWidgetProvider.requestUpdate(this);
            }
        };
        if (isLocked()) {
            unlockAndRun(toggle);
        } else {
            toggle.run();
        }
    }

    private void syncTile() {
        Tile tile = getQsTile();
        if (tile == null) return;
        var store = new FocusStore(this);
        boolean active = store.bedtimeEnabled();
        tile.setState(active ? Tile.STATE_ACTIVE : Tile.STATE_INACTIVE);
        tile.setLabel("睡前守护");
        tile.setSubtitle(active
                ? CompanionWidgetProvider.formatClock(store.bedtimeStart()) + "–"
                        + CompanionWidgetProvider.formatClock(store.bedtimeEnd())
                : "已关闭");
        tile.updateTile();
    }
}
