package org.botheart.companion;

final class StudyLifecycle {
    private StudyLifecycle() {}

    static boolean canStart(String status, long endsAt, long now) {
        return endsAt > now && ("pending".equals(status) || "started".equals(status));
    }

    static boolean canRestore(String status) {
        return switch (status) {
            case "pending", "active", "interrupted", "permission" -> true;
            default -> false;
        };
    }

    static boolean shouldReportStopped(String localStatus, String localId, String taskId) {
        return taskId.equals(localId) && ("stopped".equals(localStatus) || "ended".equals(localStatus));
    }
}
