package org.botheart.companion;

import android.app.PendingIntent;
import android.content.Intent;
import android.service.quicksettings.Tile;
import android.service.quicksettings.TileService;

/** HyperOS / Android 控制中心快捷磁贴：一键从任意界面唤起「心」语音助理浮层。 */
public final class HeartAssistantTileService extends TileService {
    @Override
    public void onStartListening() {
        super.onStartListening();
        Tile tile = getQsTile();
        if (tile == null) return;
        boolean isDefault = AssistantStatusHelper.isDefaultAssistant(this);
        tile.setState(isDefault ? Tile.STATE_ACTIVE : Tile.STATE_INACTIVE);
        tile.setLabel("唤起心助理");
        tile.setSubtitle(isDefault ? "默认助理" : "语音控机");
        tile.updateTile();
    }

    @Override
    public void onClick() {
        super.onClick();
        Runnable openOverlay = () -> {
            var intent = new Intent(this, HeartAssistantActivity.class)
                    .setFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                            | Intent.FLAG_ACTIVITY_CLEAR_TOP
                            | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            var pending = PendingIntent.getActivity(
                    this, 822, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            startActivityAndCollapse(pending);
        };
        if (isLocked()) {
            unlockAndRun(openOverlay);
        } else {
            openOverlay.run();
        }
    }
}
