package org.botheart.companion;

final class StudyLifecycle {
    private StudyLifecycle() {}

    static boolean canStart(String status, long endsAt, long now) {
        return endsAt > now && ("pending".equals(status) || "started".equals(status));
    }

    static boolean canConfirmStart(String requestedId, String currentId, String status, long endsAt, long now) {
        return requestedId.equals(currentId) && canStart(status, endsAt, now);
    }

    static boolean shouldStopLocal(String localStatus, String localId, long localEnd, long now,
                                   String currentId, String currentStatus) {
        if (localId == null || !canRestore(localStatus)) return false;
        if (localId.equals(currentId)) return "stopped".equals(currentStatus);
        // An expired task is absent from the server response. Let the service finish its final sample.
        return localEnd > now;
    }

    static boolean startRejected(int code) {
        return code == 401 || code == 403 || code == 404 || code == 409 || code == 410;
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
