package org.botheart.companion;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotEquals;
import static org.junit.Assert.assertTrue;

import java.util.List;
import org.junit.Test;

public class PhoneAgentPhase1Test {

    @Test
    public void normalizedBoundsAndPixelMappingRoundTripCleanly() {
        int[] norm = UiSnapshotMath.toNormalizedBounds(108, 240, 972, 480, 1080, 2400);
        assertArrayEquals(new int[]{100, 100, 900, 200}, norm);
        assertEquals(540f, UiSnapshotMath.toPixelCoord(500, 1080), 2.0f);
        assertEquals(1f, UiSnapshotMath.toPixelCoord(0, 1080), 0.1f);
        assertEquals(1079f, UiSnapshotMath.toPixelCoord(1000, 1080), 0.1f);
    }

    @Test
    public void stateHashToleratesMinorJitterAndDetectsRealChange() {
        String h1 = UiSnapshotMath.computeStateHash("com.sankuai.meituan", List.of(
                new UiSnapshotMath.NodeSig("Button", "搜索", "", 802, 101, 960, 150)));
        String h2 = UiSnapshotMath.computeStateHash("com.sankuai.meituan", List.of(
                new UiSnapshotMath.NodeSig("Button", "搜索", "", 804, 99, 962, 152)));
        String h3 = UiSnapshotMath.computeStateHash("com.sankuai.meituan", List.of(
                new UiSnapshotMath.NodeSig("Button", "加入购物车", "", 802, 101, 960, 150)));
        assertEquals(h1, h2);
        assertNotEquals(h1, h3);
    }

    @Test
    public void boundsDriftDetectsMovedNodes() {
        int[] orig = new int[]{100, 200, 300, 260};
        int[] slight = new int[]{120, 210, 320, 270};
        int[] moved = new int[]{100, 400, 300, 460};
        assertFalse(UiSnapshotMath.isBoundsMoved(orig, slight, 50));
        assertTrue(UiSnapshotMath.isBoundsMoved(orig, moved, 50));
    }

    @Test
    public void compactFlagsEncodeStateCorrectly() {
        assertEquals("c,e,f", UiSnapshotMath.buildCompactFlags(true, false, true, false, false, false, true, true));
        assertEquals("s,d", UiSnapshotMath.buildCompactFlags(false, false, false, true, false, false, false, false));
    }

    @Test
    public void deepLinkRegistryParsesAndEncodesSafelyAndLocksOnLockscreen() {
        String sample = "[{\"id\":\"meituan_search\",\"app_name\":\"美团\",\"package\":\"com.sankuai.meituan\",\"uri_template\":\"imeituan://www.meituan.com/search?q={query}\"}]";
        var entries = DeepLinkRegistry.parseEntries(sample);
        assertEquals(1, entries.size());
        var e = entries.get("meituan_search");
        assertEquals("imeituan://www.meituan.com/search?q=%E9%9C%B8%E7%8E%8B%E8%8C%B6%E5%A7%AC", DeepLinkRegistry.buildUri(e, "霸王茶姬"));
        assertTrue(PhoneActionExecutor.requiresUnlockedDevice("open_deeplink"));
    }
}
