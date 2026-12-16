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

    @Test
    public void appliesStreamingDeltaAndReplaceEvents() {
        String text = ChatSession.applyStreamEvent("", "delta", "你好");
        text = ChatSession.applyStreamEvent(text, "delta", "，我在");
        assertEquals("你好，我在", text);
        text = ChatSession.applyStreamEvent(text, "replace", "修正后的回复");
        assertEquals("修正后的回复", text);
        text = ChatSession.applyStreamEvent(text, "status", "正在调用工具…");
        assertEquals("修正后的回复", text);
    }

    @Test
    public void deduplicatesOlderPrependAndRedactsConnectionToken() {
        var existing = List.of(line("m2", "mid"), line("m3", "new"));
        var older = List.of(line("m1", "old"), line("m2", "mid-dup"));
        var prepended = ChatSession.prependDeduplicated(existing, older);
        assertEquals(List.of(line("m1", "old"), line("m2", "mid-dup"), line("m3", "new")), prepended);

        var conn = new ChatConnection("https://example.com", "super-secret-token-xyz", "id-1");
        String rendered = conn.toString();
        assertEquals("ChatConnection[origin=https://example.com, token=<redacted>, identity=id-1]", rendered);
    }
}
