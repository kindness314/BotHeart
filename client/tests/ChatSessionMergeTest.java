package org.botheart.companion;

import static org.junit.Assert.assertEquals;

import java.util.List;
import org.junit.Test;

public final class ChatSessionMergeTest {
    private static ChatSession.Line line(String id, String text) {
        return new ChatSession.Line(id, false, text, List.of(), false);
    }

    @Test
    public void preservesOlderLoadedHistoryWhenLatestPageRefreshes() {
        var existing = List.of(line("m1", "old1"), line("m2", "old2"), line("m3", "mid"), line("m4", "new1"));
        var latest = List.of(line("m3", "mid"), line("m4", "new1"), line("m5", "new2"));
        var merged = ChatSession.mergeLatestPage(existing, latest);
        assertEquals(List.of(line("m1", "old1"), line("m2", "old2"), line("m3", "mid"), line("m4", "new1"), line("m5", "new2")), merged);
    }

    @Test
    public void replacesWhenNoOlderPrefixExists() {
        var existing = List.of(line("m3", "mid"), line("m4", "new1"));
        var latest = List.of(line("m3", "mid"), line("m4", "new1"), line("m5", "new2"));
        var merged = ChatSession.mergeLatestPage(existing, latest);
        assertEquals(latest, merged);
    }
}
