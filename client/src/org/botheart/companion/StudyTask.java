package org.botheart.companion;

import org.json.JSONObject;

public record StudyTask(String id, String subject, long endsAt, String status, String source) {
    static StudyTask parse(JSONObject value) {
        if (value == null) return null;
        var task = new StudyTask(value.optString("id"), value.optString("subject"), value.optLong("ends_at"),
                value.optString("status"), value.optString("source"));
        if (task.id.isBlank() || task.subject.isBlank() || task.endsAt <= 0) return null;
        return switch (task.status) {
            case "pending", "started", "stopped" -> task;
            default -> null;
        };
    }

    boolean pending() { return status.equals("pending") && endsAt > System.currentTimeMillis(); }

    boolean startable() { return StudyLifecycle.canStart(status, endsAt, System.currentTimeMillis()); }
}
